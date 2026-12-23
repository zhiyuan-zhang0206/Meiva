// meiva:note
// A refusal from the host's Chat API. `code` is the host's wire reason when it sent one, and
// `retryable` is what the host said about this exact request; a body without the field falls back
// to the statuses that mean the same request may pass later.
// meiva:link ui/web/src/docs/frontend-state/api-requests.md
export class ApiError extends Error {
  status: number;
  code?: string;
  retryable: boolean;
  /** The server's own words, when its answer carried any. */
  detail?: string;
  constructor(
    status: number, message: string,
    body?: { readonly code?: unknown; readonly retryable?: unknown; readonly detail?: unknown },
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.retryable = typeof body?.retryable === "boolean"
      ? body.retryable
      : status === 408 || status === 429 || status >= 500;
    if (typeof body?.code === "string") this.code = body.code;
    if (typeof body?.detail === "string") this.detail = body.detail;
  }
}
