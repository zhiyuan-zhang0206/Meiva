// meiva:note
// Operation keys use randomUUID where the origin offers it; plain-HTTP origins
// have only getRandomValues.
export interface KeySource {
  readonly randomUUID: (() => string) | null;
  getRandomValues(bytes: Uint8Array): Uint8Array;
}

// meiva:note
// The host's Chat API as the shells see it: one same-origin request. system-transport.ts builds
// this from the real fetch; tests build it from a double that answers what the host would.
// meiva:link ui/web/src/docs/frontend-state/api-requests.md
export interface HttpTransport {
  readonly fetch: (url: string, init: RequestInit) => Promise<Response>;
}

export type PageHandle = Pick<Document, "visibilityState" | "hasFocus" | "addEventListener" | "removeEventListener"> & {
  readonly defaultView: Pick<Window, "addEventListener" | "removeEventListener"> | null;
};

export interface Diagnostics {
  warn(message: string): void;
  error(message: string, cause: unknown): void;
}

// meiva:note
// The page the shells run in: its visibility and focus events, and where a caught failure is
// reported. system-transport.ts builds it from `document` and the console; tests hand in doubles.
export interface PagePort {
  readonly page: PageHandle;
  readonly diagnostics: Diagnostics;
}
