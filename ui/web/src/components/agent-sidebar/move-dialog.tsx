"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type SubmitEvent } from "react";

import { Button } from "@/components/ui/button";
import { InlineError } from "@/components/ui/inline-error";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import { errMsg } from "@/lib/contracts/errors";
import { liveConversationLabel, type LiveConversationLink } from "@/lib/contracts/types";
import { cn } from "@/lib/format/utils";
import { FLEX, FLEX_COL } from "@/lib/layout/layout";
import { RETRY } from "@/lib/shared-copy";
import type { MoveSubmission } from "@/lib/transport/api";
import { useApi, useLiveChatView } from "@/lib/transport/transport-context";

const HOST_CLASS = "inline-flex items-center rounded-md border px-2.5 py-1 text-xs leading-4 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-45";

function HostChoices({ from, selected, onSelect }: {
  from: string;
  selected: string | null;
  onSelect: (host: string) => void;
}) {
  const api = useApi();
  const hosts = useQuery({
    queryKey: ["agent-creation", "options"],
    queryFn: ({ signal }) => api.agentCreation.options(signal),
    staleTime: 30_000,
    retry: false,
  });
  if (hosts.isPending) return <Spinner label="Loading the Hosts…" />;
  if (hosts.isError) {
    return (
      <InlineError onRetry={() => { void hosts.refetch(); }} retryDisabled={hosts.isFetching} retryLabel={RETRY}>
        Could not load the Hosts.
      </InlineError>
    );
  }
  const others = hosts.data.machines.filter((row) => row.node !== from);
  if (others.length === 0) return <p className="text-xs text-muted-foreground">There is no other Host.</p>;
  return (
    <div role="group" aria-label="Host" className={cn("flex-wrap gap-1.5", FLEX)}>
      {others.map((row) => {
        const offline = row.state !== "responding";
        return (
          <button
            key={row.node}
            type="button"
            disabled={offline}
            aria-pressed={row.node === selected}
            title={offline ? (row.error ?? "Unavailable") : undefined}
            className={cn(HOST_CLASS, row.node === selected ? "border-primary bg-primary font-medium text-primary-foreground" : "border-border text-muted-foreground")}
            onClick={() => { onSelect(row.node); }}
          >
            {offline ? `${row.node} (offline)` : row.node}
          </button>
        );
      })}
    </div>
  );
}

/** Move one Agent to another Host, or finish or take back a move that did not finish.
 *  Closing it only stops watching: the Host carries the move on. */
export function MoveDialog({ link, onClose }: { link: LiveConversationLink; onClose: () => void }) {
  const api = useApi();
  const refreshRoster = useLiveChatView()?.refreshRoster;
  const [host, setHost] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [lines, setLines] = useState<readonly string[]>([]);
  const [running, setRunning] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const watching = useRef<AbortController | null>(null);
  useEffect(() => () => watching.current?.abort(), []);

  async function run(submission: MoveSubmission) {
    const controller = new AbortController();
    watching.current = controller;
    setRunning(true);
    setRefusal(null);
    setLines([]);
    try {
      await api.moveAgent(link.agent, submission, (line) => setLines((said) => [...said, line]), controller.signal);
      await refreshRoster?.();
      onClose();
    } catch (error: unknown) {
      if (controller.signal.aborted) return;
      setRefusal(errMsg(error));
      setRunning(false);
      await refreshRoster?.();
    }
  }

  function move(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (host !== null && reason.trim() !== "") void run({ to: host, message: reason.trim() });
  }

  const unfinished = link.moving_to;
  const refused = refusal === null ? null : <p role="alert" className="whitespace-pre-wrap break-words text-xs text-destructive">{refusal}</p>;
  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open) onClose(); }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/50" />
        <Dialog.Content
          aria-describedby={undefined}
          className={cn("fixed left-1/2 top-[calc(var(--visual-viewport-height,100dvh)/2)] z-50 max-h-[calc(var(--visual-viewport-height,100dvh)-2rem)] w-[min(26rem,calc(100vw-2rem))] -translate-x-1/2 -translate-y-1/2 gap-3 overflow-y-auto rounded-xl border border-border bg-card p-4 text-card-foreground shadow-lg", FLEX, FLEX_COL)}
        >
          <Dialog.Title className="break-words text-sm font-medium">{`Move ${liveConversationLabel(link)} to another Host`}</Dialog.Title>
          {running ? (
            <>
              <ul aria-live="polite" className="space-y-1 break-words font-mono text-xs text-muted-foreground">
                {lines.map((line, index) => <li key={index}>{line}</li>)}
              </ul>
              <Spinner label="Moving…" />
              <p className="text-xs text-muted-foreground">Closing this does not stop the move.</p>
              <div className={cn("justify-end", FLEX)}>
                <Button variant="outline" size="sm" onClick={onClose}>Close</Button>
              </div>
            </>
          ) : unfinished ? (
            <>
              <p className="text-xs text-muted-foreground">{`The move to Host ${unfinished} is committed but not finished.`}</p>
              {refused}
              <div className={cn("flex-wrap justify-end gap-2", FLEX)}>
                <Button variant="outline" size="sm" onClick={() => { void run({ cancel: true }); }}>Keep it here</Button>
                <Button size="sm" onClick={() => { void run({ to: unfinished }); }}>Finish the move</Button>
              </div>
            </>
          ) : (
            <form className={cn("gap-3", FLEX, FLEX_COL)} onSubmit={move}>
              <HostChoices from={link.node ?? ""} selected={host} onSelect={setHost} />
              <Textarea
                aria-label="Reason"
                placeholder="Why is it moving? The agent reads this."
                rows={2}
                maxLength={4000}
                required
                value={reason}
                onChange={(event) => setReason(event.target.value)}
              />
              {refused}
              <div className={cn("justify-end gap-2", FLEX)}>
                <Button variant="outline" size="sm" onClick={onClose}>Cancel</Button>
                <Button type="submit" size="sm" disabled={host === null || reason.trim() === ""}>Move</Button>
              </div>
            </form>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
