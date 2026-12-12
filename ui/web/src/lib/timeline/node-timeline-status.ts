export type MessageReceiptStatus = "queued" | "delivered" | "processing" | "done";

export type TimelineBodyUnavailableReason =
  | "owner_unreachable"
  | "read_timeout"
  | "read_failed"
  | "record_pending";

export interface TimelineFreshness {
  readonly execution:
    | {
        readonly status: "running" | "idle";
        readonly evidence: "live" | "last_known";
        readonly observedAt: string;
      }
    | null;
  readonly index: {
    readonly status: "current" | "behind" | "owner_unreachable" | "unknown";
    readonly watermark: { readonly cursor: string; readonly sourceAt: string } | null;
  };
  readonly providerActivityAt: string | null;
}
