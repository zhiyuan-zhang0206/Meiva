"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { useState, type SyntheticEvent } from "react";

import { Button } from "@/components/ui/button";
import {
  liveConversationLabel,
  MAX_LABEL_LENGTH,
  validateLabelDraft,
  type LiveConversationLink,
} from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_COL } from "@/lib/layout/layout";

const MAX_FORK_PROMPT_LENGTH = 16_384;

/** Fork an Agent into an independent session on the same host and harness. */
export function ForkDialog({ link, working, onSubmit, onClose }: {
  link: LiveConversationLink;
  working?: boolean;
  onSubmit: (options: { label: string; prompt?: string }) => Promise<void>;
  onClose: () => void;
}) {
  const sourceLabel = liveConversationLabel(link);
  const [label, setLabel] = useState("");
  const [prompt, setPrompt] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(event: SyntheticEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    const checkedLabel = validateLabelDraft(label);
    if (!checkedLabel.ok) {
      setError(checkedLabel.error);
      return;
    }
    const trimmedPrompt = prompt.trim();
    setError(null);
    setSubmitting(true);
    try {
      await onSubmit({
        label: checkedLabel.value,
        ...(trimmedPrompt.length > 0 ? { prompt: trimmedPrompt } : {}),
      });
      onClose();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open && !submitting) onClose(); }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/50" />
        <Dialog.Content
          aria-describedby={undefined}
          className={cn(
            "fixed left-1/2 top-[calc(var(--visual-viewport-height,100dvh)/2)] z-50 w-[min(26rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 gap-3 rounded-xl border border-border bg-card p-4 text-card-foreground shadow-lg",
            FLEX,
            FLEX_COL,
          )}
        >
          <Dialog.Title className="break-words text-sm font-medium">{`Fork ${sourceLabel}`}</Dialog.Title>
          {working && (
            <p className="text-xs text-muted-foreground">
              Runs automatically when the current turn ends.
            </p>
          )}
          <form onSubmit={(e) => void handleSubmit(e)} className={cn("gap-3", FLEX, FLEX_COL)}>
            <label className={cn("gap-1 text-xs text-muted-foreground", FLEX, FLEX_COL)}>
              <span>Label (optional)</span>
              <input
                type="text"
                aria-label="Fork label"
                autoComplete="off"
                spellCheck={false}
                maxLength={MAX_LABEL_LENGTH}
                value={label}
                disabled={submitting}
                onChange={(event) => setLabel(event.target.value)}
                placeholder={`Fork of ${sourceLabel}`}
                className="w-full rounded-md border border-border bg-transparent px-2.5 py-1.5 text-sm text-foreground outline-none focus-visible:ring-1 focus-visible:ring-ring"
              />
            </label>
            <label className={cn("gap-1 text-xs text-muted-foreground", FLEX, FLEX_COL)}>
              <span>Initial prompt (optional)</span>
              <textarea
                aria-label="Initial prompt"
                rows={3}
                maxLength={MAX_FORK_PROMPT_LENGTH}
                value={prompt}
                disabled={submitting}
                onChange={(event) => setPrompt(event.target.value)}
                placeholder="Leave blank to keep the forked agent idling…"
                className="w-full resize-y rounded-md border border-border bg-transparent px-2.5 py-1.5 text-sm text-foreground outline-none focus-visible:ring-1 focus-visible:ring-ring"
              />
            </label>
            {error && (
              <p role="alert" className="text-xs text-destructive">{error}</p>
            )}
            <div className={cn("justify-end gap-2", FLEX)}>
              <Button type="button" variant="ghost" size="sm" disabled={submitting} onClick={onClose}>
                Cancel
              </Button>
              <Button type="submit" size="sm" disabled={submitting}>
                {submitting ? "Forking…" : working ? "Schedule fork" : "Fork"}
              </Button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
