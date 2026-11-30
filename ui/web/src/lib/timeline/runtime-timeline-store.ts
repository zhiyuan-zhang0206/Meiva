import type { BackendTimelineItem, RuntimeTimelinePage, TimelineDraftEvent } from "../contracts/types";

type Event = RuntimeTimelinePage["items"][number];
type ItemKind = BackendTimelineItem["kind"];

const itemKind: Partial<Record<Event["kind"], ItemKind>> = {
  input: "inbound_chat",
  prompt: "system_prompt",
  standing_note: "system_marker",
  system_return: "system_marker",
  reply: "agent_chat",
  reasoning: "agent_reasoning",
  tool_call: "agent_code",
  tool_result: "code_output",
  attachment: "attach",
  compact: "inbound_compact_summary",
  history_gap: "system_marker",
};

function unavailableText(state: Event["body_state"]): string {
  if (state === "expired" || state === "withdrawn") return "status:Content is no longer available.";
  return "status:Content is temporarily unavailable.";
}

export function compareSeq(a: string, b: string): number {
  if (a === b) return 0;
  return BigInt(a) < BigInt(b) ? -1 : 1;
}

interface DraftBlock {
  seq: string;
  text: string | null;
}

export class RuntimeTimelineStore {
  private readonly confirmed = new Map<string, { event: Event; item: BackendTimelineItem }>();
  private readonly drafts = new Map<string | null, DraftBlock>();
  private readonly fence = new Set<string | null>();
  private fenceComplete = false;
  private fenceCursor: string | null = null;
  private head = "0";
  private epoch = 0;
  private turn: string | null = null;
  private rendered: BackendTimelineItem[] = [];
  private sequence = "0";
  private context: string | null = null;
  private older: string | null = null;
  private readonly listeners = new Set<() => void>();

  constructor(readonly agentId: number) {}

  get contextId() { return this.context; }
  get scan() { return this.sequence; }
  get target() { return this.head; }
  olderBefore() { return this.older; }
  get nextFence() { return this.fenceCursor; }
  get working() { return this.turn !== null; }

  readonly items = (): BackendTimelineItem[] => this.rendered;

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  observeHead(head: string): void {
    if (compareSeq(head, this.head) > 0) this.head = head;
  }

  acceptPage(page: RuntimeTimelinePage, kind: "tail" | "after" | "older" | "around" | "hydrate"): boolean {
    if (page.reset_window) return false;
    const newWindow = kind === "tail";
    if (!newWindow && this.context !== page.active_context_id) return false;
    if (newWindow) {
      this.confirmed.clear();
      this.clearDrafts();
    }
    if (newWindow || kind === "after") this.applyHead(page);
    if (newWindow || kind === "older") this.older = page.older_before_seq;
    for (const event of page.items) {
      if (event.agent_id !== this.agentId) continue;
      const item = this.itemFor(event, page.rendered[event.seq], page.quote_eligible.includes(event.seq));
      if (item === null) continue;
      if (kind === "hydrate" && !this.confirmed.has(event.source_key)) continue;
      const prior = this.confirmed.get(event.source_key);
      if (kind !== "after" && prior?.event.body_state === "available" && event.body_state !== "available") continue;
      this.confirmed.set(event.source_key, { event, item });
    }
    this.publish();
    return true;
  }

  applyFence(page: RuntimeTimelinePage): boolean {
    if (this.context !== page.active_context_id || this.turn !== page.active_turn_id) return false;
    for (const block of page.fence) {
      this.fence.add(null);
      this.fence.add(block);
      this.drafts.delete(null);
      this.drafts.delete(block);
    }
    this.fenceComplete = page.fence_after_seq === null;
    this.fenceCursor = page.fence_after_seq;
    this.publish();
    return true;
  }

  clearDrafts(): void {
    this.drafts.clear();
    this.fenceComplete = false;
    this.fenceCursor = null;
    this.publish();
  }

  draft(event: TimelineDraftEvent): void {
    if (!this.fenceComplete || compareSeq(this.sequence, this.head) < 0 || event.agent_id !== this.agentId || event.context_id !== this.context
        || event.epoch !== this.epoch || event.turn_id !== this.turn || this.fence.has(event.block_id)) return;
    const previous = this.drafts.get(event.block_id);
    if (!previous && this.drafts.size >= 128) return;
    if (previous && compareSeq(event.delta_seq, previous.seq) <= 0) return;
    const contiguous = BigInt(event.delta_seq) === BigInt(previous?.seq ?? "0") + BigInt(1);
    let text: string | null = event.op === "clear" ? "" : null;
    if (event.op === "append" && contiguous && previous?.text !== null) {
      const next = (previous?.text ?? "") + event.text;
      if (next.length <= 256 * 1024) text = next;
    }
    this.drafts.set(event.block_id, { seq: event.delta_seq, text });
    this.publish();
  }

  pending(seqLimit: number): string[] {
    return Array.from(this.confirmed.values())
      .filter(({ event }) => ["offline", "timeout", "budget_exhausted", "revision_pending"].includes(event.body_state))
      .slice(-seqLimit).map(({ event }) => event.seq);
  }

  private applyHead(page: RuntimeTimelinePage): void {
    if (this.turn !== page.active_turn_id || this.context !== page.active_context_id || this.epoch !== page.active_epoch) {
      this.drafts.clear();
      this.fence.clear();
    }
    this.context = page.active_context_id;
    this.epoch = page.active_epoch;
    this.turn = page.active_turn_id;
    this.sequence = page.scanned_through;
    this.observeHead(page.head_seq);
    this.applyFence(page);
  }

  private itemFor(event: Event, rendered: RuntimeTimelinePage["rendered"][string] | undefined, quoteEligible: boolean): BackendTimelineItem | null {
    if (rendered) return {
      ...rendered, item_id: event.source_key, source: rendered.source ?? null,
      inbound_id: rendered.inbound_id ?? null, created_at: rendered.created_at ?? null,
      runtimeSeq: event.seq, runtimeQuoteEligible: quoteEligible, reading_locator: `runtime:v2:${event.seq}`,
    };
    if (itemKind[event.kind] === undefined) return null;
    return {
      item_id: event.source_key, source: null, inbound_id: null, created_at: null,
      kind: "system_marker", show_timestamp: false, payload: unavailableText(event.body_state), runtimeSeq: event.seq, reading_locator: `runtime:v2:${event.seq}`,
    };
  }

  private publish(): void {
    this.rendered = Array.from(this.confirmed.values()).sort((a, b) => compareSeq(a.event.seq, b.event.seq))
      .map(({ item }) => item);
    for (const [id, draft] of this.drafts) {
      if (!draft.text) continue;
      this.rendered.push({
        item_id: `live.runtime.${this.turn}.${id ?? "turn"}`,
        kind: "agent_chat", user_facing: false, payload: draft.text, created_at: null, source: null, inbound_id: null, partial: true, show_timestamp: false,
      });
    }
    for (const listener of this.listeners) listener();
  }
}
