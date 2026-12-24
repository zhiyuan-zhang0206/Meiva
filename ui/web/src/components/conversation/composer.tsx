"use client";

import type { AgentUuid, ChatQuote, CommandItem, SentFile } from "@/lib/contracts/types";
import type { HostAttachmentUpload } from "@/lib/transport/host/live";

import { useQuery } from "@tanstack/react-query";
import { X } from "lucide-react";
import { useCallback, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, type Ref } from "react";

import {
  ComposerAttachmentStrip,
  ComposerMetaRow,
  handleComposerKeyDown,
} from "@/components/conversation/composer-helpers";
import {
  draftKey,
  quoteKey,
  readQuote,
} from "@/components/conversation/composer-session";
import { useComposerUploads } from "@/components/conversation/composer-uploads";
import {
  parseSlash,
  SlashAutocomplete,
  type SlashAutocompleteHandle,
} from "@/components/conversation/slash-autocomplete";
import { QuoteBlock } from "@/components/content/quote-block";
import { Button } from "@/components/ui/button";
import { SendButton } from "@/components/ui/send-button";
import { Textarea } from "@/components/ui/textarea";
import { useDeployState } from "@/lib/transport/deploy-state";
import { newOperationKey } from "@/lib/transport/operation-key";
import type { HostCommandCatalog } from "@/lib/transport/transport-context";
import type { Diagnostics } from "@/lib/transport/transport";
import { errMsg } from "@/lib/contracts/errors";
import { useBrowser } from "@/lib/browser/browser-provider";
import { readSession, removeSession, writeSession } from "@/lib/state/agent-session";
import { useLocalSends, type ReturnedSend } from "@/lib/state/local-sends";
import { restoredDraft, retractedDraft, returnedId } from "./returned-draft";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import { cn } from "@/lib/format/utils";
import { useCoarsePointer } from "@/lib/input/use-coarse-pointer";
import {
  FLEX,
  FLEX_1,
  FLEX_COL,
  HUMAN_MESSAGE_TEXT_CLASS,
  MIN_W_0,
} from "@/lib/layout/layout";

// meiva:note
// The composer's own bottom band: a 1px rule, 12px (`pt-3`), the control row,
// 24px (`pb-6`) of viewport clearance — 73px at rest.
// The control row's minimum is the composer's own 36px controls (the `size-9`
// upload button and the `min-h-9` textarea). The band belongs to the composer
// alone: the sidebar footer draws a rule of its own, and the two are never
// aligned by design.
// meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/bottom-rules.md
const COMPOSER_BAND_CLASS = "border-t border-border pt-3 pb-6";
const COMPOSER_BAND_ROW_CLASS = "min-h-9";

const NO_COMMANDS: CommandItem[] = [];

export type ComposerMode = "disabled" | "idle" | "busy";

export interface ComposerHandle {
  /** Takes a passage the reader chose to quote. From then on the composer alone holds it. */
  quote: (selected: ChatQuote) => void;
}

interface Props {
  ref?: Ref<ComposerHandle>;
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
  /** Resolves false when the host did not take the message; the composer then takes it back. */
  onSend: (content: string, files: readonly SentFile[], clientMessageId: string, quote?: ChatQuote) => Promise<boolean>;
  quoteAddress?: AgentUuid;
  onStop: () => void;
  focusToken?: number;
  draftAddress?: AgentUuid;
  maxWidthCss?: string;
  suggestions?: readonly string[] | null;
}

const stagedKeys = (agent: AgentUuid | undefined): string[] =>
  agent === undefined ? [] : (useStagedUploads.getState().byAgent[agent] ?? []).map((entry) => entry.key);

export function Composer({
  ref,
  diagnostics,
  mode,
  canSend = true,
  hostUploads,
  hostCommands,
  emptyConversation = false,
  onSend,
  onStop,
  quoteAddress,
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
  const recordKey = draftId ?? "";
  // The latest failed send still in the draft, whose reason the alert gives.
  const failed = useLocalSends((s) => s.restored[recordKey]?.entries.at(-1));
  const valueRef = useRef(value);
  useLayoutEffect(() => { valueRef.current = value; }, [value]);

  const {
    attachments,
    hasFailedStage,
    stageFiles,
    removeAttachment,
    retryAttachment,
    takeSubmittedAttachments,
  } = useComposerUploads({
    agent: draftId,
    objectUrls,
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
    staleTime: 0,
    refetchOnWindowFocus: true,
    retry: false,
  });
  const commands = hostCommands !== undefined ? commandCatalog : NO_COMMANDS;
  const taRef = useRef<HTMLTextAreaElement>(null);
  useImperativeHandle(ref, () => ({
    quote: (selected) => {
      setQuote(selected);
      if (quoteId !== undefined) writeSession(session, quoteKey(quoteId), JSON.stringify(selected));
      taRef.current?.focus({ preventScroll: true });
    },
  }), [quoteId, session]);
  const clearQuote = () => {
    setQuote(null);
    if (quoteId !== undefined) removeSession(session, quoteKey(quoteId));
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

  useLayoutEffect(() => {
    const hasText = Boolean(value.trim());
    const saved = hasText && draftId !== undefined && writeSession(session, draftKey(draftId), value);
    if (!hasText && draftId !== undefined) removeSession(session, draftKey(draftId));
    deploy?.setDraft(!hasText ? "empty" : saved ? "saved" : "unsaved");
  }, [deploy, value, draftId, session]);

  // A failed send comes back ahead of whatever has been written since, so neither is lost.
  const restore = useCallback((returned: readonly ReturnedSend[]) => {
    const added = returned.map((entry) => {
      let text = entry.content;
      let setsQuote = false;
      if (entry.quote) {
        if (quoteRef.current === null) {
          setsQuote = true;
          quoteRef.current = entry.quote;
          setQuote(entry.quote);
          if (quoteId !== undefined) writeSession(session, quoteKey(quoteId), JSON.stringify(entry.quote));
        } else {
          text = `${entry.quote.text.replace(/^/gm, "> ")}\n\n${text}`;
        }
      }
      if (draftId !== undefined) useStagedUploads.getState().putBack(draftId, entry.attachments);
      return {
        id: entry.id, text, setQuote: setsQuote, attachmentKeys: entry.attachments.map((att) => att.key),
        reason: useLocalSends.getState().reasons[entry.id] ?? null,
        asSent: text === entry.content && (entry.quote ? setsQuote : quoteRef.current === null),
      };
    });
    const store = useLocalSends.getState();
    const next = restoredDraft(store.restored[recordKey], valueRef.current, added);
    valueRef.current = next.draft;
    setValue(next.draft);
    store.keepRestored(recordKey, {
      ...next, quoteText: quoteRef.current?.text ?? null, attachmentKeys: stagedKeys(draftId),
    });
  }, [draftId, recordKey, quoteId, session]);

  // The host turned out to hold a returned message: take it out again, unless it was edited.
  const retract = useCallback((ids: readonly string[]) => {
    const store = useLocalSends.getState();
    const record = store.restored[recordKey];
    if (record === undefined) return;
    const next = retractedDraft(record, {
      text: valueRef.current, quoteText: quoteRef.current?.text ?? null, attachmentKeys: stagedKeys(draftId),
    }, new Set(ids));
    store.keepRestored(recordKey, next.record);
    if (next.removed.length === 0) return;
    valueRef.current = next.record.draft;
    setValue(next.record.draft);
    if (next.removed.some((entry) => entry.setQuote)) {
      quoteRef.current = null;
      setQuote(null);
      if (quoteId !== undefined) removeSession(session, quoteKey(quoteId));
    }
    if (draftId !== undefined) {
      const keys = next.removed.flatMap((entry) => entry.attachmentKeys);
      useStagedUploads.getState().drop(draftId, keys);
    }
  }, [draftId, recordKey, quoteId, session]);

  useEffect(() => {
    if (draftId === undefined) return;
    const takeBack = () => {
      const returned = useLocalSends.getState().takeReturned(draftId);
      if (returned.length > 0) restore(returned);
      const arrived = useLocalSends.getState().takeArrivals(draftId);
      if (arrived.length > 0) retract(arrived);
    };
    takeBack();
    return useLocalSends.subscribe(takeBack);
  }, [draftId, restore, retract]);

  // The draft, its quote and its files leave the composer at once; the send goes on without it,
  // also after the reader moves to another conversation.
  const send = (content: string) => {
    const sendingQuote = quote;
    // Before the attachments leave the composer, which is part of what must be unchanged.
    const id = returnedId(useLocalSends.getState().restored[recordKey], {
      text: content, quoteText: sendingQuote?.text ?? null, attachmentKeys: stagedKeys(draftId),
    }) ?? newOperationKey();
    const { taken: submitted, files } = takeSubmittedAttachments();
    if (suggestions) {
      setReplySelection({ options: suggestions, index: replyIndex, consumed: true });
    }
    useLocalSends.getState().keepRestored(recordKey, undefined);
    setValue("");
    setCaret(0);
    quoteRef.current = null;
    if (sendingQuote) clearQuote();
    const finish = draftId === undefined ? undefined : useLocalSends.getState().begin(draftId);
    void onSend(content, files, id, sendingQuote ?? undefined)
      .catch((error: unknown) => {
        diagnostics.warn(`[composer] send failed: ${errMsg(error)}`);
        return false;
      })
      .then((ok) => {
        if (ok) {
          if (draftId !== undefined) useStagedUploads.getState().drop(draftId, submitted.map((entry) => entry.key));
          return;
        }
        const returned = { id, content, quote: sendingQuote, attachments: submitted };
        if (draftId === undefined) restore([returned]);
        else useLocalSends.getState().giveBack(draftId, returned);
      })
      .finally(finish);
  };

  const submit = () => {
    if (!canSend || hasFailedStage) return;
    const content = value.trim();
    if (quote && !content) return;
    if (!content && attachments.length === 0) return;
    send(content);
  };

  const runCommand = (cmd: CommandItem) => {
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

  const canReceiveFiles = draftId !== undefined && hostUploads !== undefined && canSend &&
    mode !== "disabled";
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
  const hasContent = !!trimmed || (!quote && attachments.length > 0);
  const coarsePointer = useCoarsePointer();
  const showStop = mode === "busy" && (!canSend || !hasContent);
  const buttonDisabled =
    mode === "disabled" ||
    (!showStop && (!canSend || hasFailedStage || !hasContent));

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
      // A wider gap reads as too airy. Everything below the rule is the band, and
      // the band is content-sized: it grows upward with the draft, so its rule
      // moves. No other column follows it: the sidebar footer's rule is its
      // own and never aligned with this one.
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
        {failed && (
          <p role="alert" className="px-0.5 text-xs text-destructive">
            {failed.reason ?? "Not sent."} The message is back in the box.
          </p>
        )}
        <ComposerMetaRow commandHint={commandHint} />
        <div className="relative">
          <SlashAutocomplete
            ref={acRef}
            commands={commands}
            query={query}
            onSelect={runCommand}
          />
          <div className={cn("gap-2 items-end", COMPOSER_BAND_ROW_CLASS, FLEX)}>
            {children}
            {/* The message being written is one box: its quote, its files, then its text. The box
                draws the border, so the text area inside is 2px short of the 36px control row. */}
            <div
              data-testid="composer-box"
              className={cn(
                "rounded-lg border border-input dark:bg-input/30 has-[textarea:disabled]:bg-input/50 dark:has-[textarea:disabled]:bg-input/80",
                FLEX, FLEX_COL, FLEX_1, MIN_W_0,
              )}
            >
              {quote && (
                <div className="px-2.5 pt-2.5 pb-1">
                  <QuoteBlock
                    quote={quote}
                    testId="composer-quote"
                    action={
                      <Button
                        variant="ghost" size="icon-xs" aria-label="Remove quote" onClick={clearQuote}
                        className="relative pointer-coarse:after:absolute pointer-coarse:after:-inset-2"
                      >
                        <X className="size-3.5" />
                      </Button>
                    }
                  />
                </div>
              )}
              <ComposerAttachmentStrip
                attachments={attachments}
                onRemove={removeAttachment}
                onRetry={retryAttachment}
              />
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
                  HUMAN_MESSAGE_TEXT_CLASS,
                  // `Textarea` sets its own size for a fine pointer from `md` up.
                  "md:pointer-fine:text-[15px] text-foreground placeholder:text-muted-foreground/60 resize-none rounded-none border-0 bg-transparent dark:bg-transparent disabled:bg-transparent dark:disabled:bg-transparent max-h-[min(50vh,calc(var(--visual-viewport-height,100dvh)*0.45))] overflow-y-auto min-h-[34px] py-[5px]",
                )}
                suppressHydrationWarning
                onKeyDown={(e) =>
                  handleComposerKeyDown(e, {
                    ac: acRef.current,
                    offeredSuggestion,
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
            </div>
            <SendButton
              data-testid="composer-send"
              state={showStop ? "stop" : "send"}
              aria-label={showStop ? "Stop current turn" : "Send message"}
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
