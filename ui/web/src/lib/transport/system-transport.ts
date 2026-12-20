import type { HttpTransport, KeySource, PagePort } from "./transport";

export function systemKeySource(): KeySource {
  return {
    randomUUID: typeof crypto.randomUUID === "function" ? () => crypto.randomUUID() : null,
    getRandomValues: (bytes) => crypto.getRandomValues(bytes),
  };
}

export function systemWallNow(): number {
  return Date.now();
}

export function systemHttpTransport(): HttpTransport {
  return { fetch: (url, init) => fetch(url, init) };
}

export function systemPagePort(): PagePort {
  return {
    get page() {
      return document;
    },
    diagnostics: {
      warn: (message) => {
        console.warn(message);
      },
      error: (message, cause) => {
        console.error(message, cause);
      },
    },
  };
}

export function systemAttachmentDigest(): Pick<SubtleCrypto, "digest"> | undefined {
  return crypto.subtle;
}
