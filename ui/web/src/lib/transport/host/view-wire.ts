import type { LiveChatViewState } from "@/lib/contracts/types";

import { validateChatViewReceipt } from "./wire-validators-generated.cjs";

export function checkChatViewReceipt(
  value: unknown,
  row: { readonly agent: string },
  key: string,
): LiveChatViewState {
  if (!validateChatViewReceipt(value) || value.agent !== row.agent || value.operation_key !== key) {
    throw new Error("Invalid live Chat display receipt.");
  }
  return value.chat_view;
}
