import type { LiveChatViewState } from "@/lib/contracts/types";

import { frozenId, record } from "./wire";

export function isChatView(value: unknown): value is LiveChatViewState {
  return record(value) && typeof value.hidden === "boolean" && typeof value.unread === "boolean" &&
    (value.seen_id === "0" || frozenId(value.seen_id)) &&
    (value.manual_unread_revision === null || frozenId(value.manual_unread_revision));
}

export function checkChatViewReceipt(value: unknown, row: { readonly agent: string; readonly generation: number }, key: string): void {
  if (!record(value) || value.agent !== row.agent || value.generation !== row.generation ||
      value.operation_key !== key || !isChatView(value.chat_view)) {
    throw new Error("Invalid live Chat display receipt.");
  }
}
