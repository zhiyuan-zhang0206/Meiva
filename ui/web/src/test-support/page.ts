import { vi, type Mock } from "vitest";

import type { PageHandle, PagePort } from "@/lib/transport/transport";

// meiva:note
// The page a test renders into: the test document unless the test hands in another, and a diagnostics sink a test can read
// instead of watching the console.
export function fakePagePort(page: PageHandle = document): PagePort & {
  diagnostics: { warn: Mock<(message: string) => void>; error: Mock<(message: string, cause: unknown) => void> };
} {
  return { page, diagnostics: { warn: vi.fn<(message: string) => void>(), error: vi.fn<(message: string, cause: unknown) => void>() } };
}
