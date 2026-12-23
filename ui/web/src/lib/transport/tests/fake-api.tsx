// meiva:note
// The suite's fake transport: the host client's whole surface, every call a `vi.fn()`, the nested
// clients (`liveChat`, `nodeSchedules`, `nodeStatus`) included. A test answers the calls it cares
// about and renders the page under `<ApiProvider api={transport}>` -- the same provider the app
// mounts -- so nothing replaces the transport module. An unanswered call rejects with its own
// name, so a test that forgot an answer fails at that call instead of on an undefined payload.
import { vi, type MockedFunction } from "vitest";
import type { ReactNode } from "react";

import type { Api } from "../api";
import { createHostApi } from "../host/api";
import { ApiProvider } from "../transport-context";

type Fake<T> = {
  [K in keyof T]: T[K] extends (...args: infer A) => infer R
    ? MockedFunction<(...args: A) => Awaited<R>> & {
        mockResolvedValue(value: unknown): void;
        mockImplementation(fn: (...args: never[]) => unknown): void;
        mockReturnValue(value: unknown): void;
      }
    : Fake<T[K]>;
};

// meiva:note
// Answers are values a test grabs from a fixture, not complete wire payloads, so the fake
// accepts whatever a fixture hands back. The argument list still comes from the real client,
// which keeps a misspelled call site and a misplaced argument a type error.
export type FakeApi = Api & Fake<Api>;

function unanswered(name: string): () => unknown {
  return () => Promise.reject(new Error(`unanswered transport call: ${name}`));
}

// meiva:note
// The member names come from the real client, built over a fetch that is never called.
function fakeOf(real: object, prefix: string): Record<string, unknown> {
  const fake: Record<string, unknown> = {};
  for (const [name, member] of Object.entries(real)) {
    fake[name] = typeof member === "function"
      ? vi.fn(unanswered(`${prefix}${name}`))
      : fakeOf(member as object, `${prefix}${name}.`);
  }
  return fake;
}

const real = createHostApi(
  { fetch: () => Promise.reject(new Error("no network in tests")) },
  () => undefined,
  () => "http://localhost",
);

// meiva:note
// One fake per test file: the module registry is per file, so no test sees another's answers.
export const transport = fakeOf(real, "") as unknown as FakeApi;

function reset(fake: Record<string, unknown>, prefix: string): void {
  for (const [name, member] of Object.entries(fake)) {
    if (typeof member === "function") {
      const method = member as MockedFunction<(...args: never[]) => unknown>;
      method.mockReset();
      method.mockImplementation(unanswered(`${prefix}${name}`));
    } else {
      reset(member as Record<string, unknown>, `${prefix}${name}.`);
    }
  }
}

// meiva:note
// Every page holds the Agent list; a test that is not about it gets one that never says anything.
function holdNoList(): void {
  transport.liveChat.followList.mockImplementation(() => ({ update: () => undefined, close: () => undefined }));
}
holdNoList();

// meiva:note
// Clear every answer and recorded call, and put the unanswered call back.
export function resetTransport(): void {
  reset(transport as unknown as Record<string, unknown>, "");
  holdNoList();
}

// meiva:note
// Render the page under the provider a test needs; the app mounts the same one.
export function ApiTestProvider({ children }: { children?: ReactNode }) {
  return <ApiProvider api={transport}>{children}</ApiProvider>;
}
