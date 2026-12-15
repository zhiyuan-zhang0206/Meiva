import { record } from "./wire-values";

export const OWNER_FILE_LIMIT = 50 * 1024 * 1024;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

export interface ChatAttachment {
  readonly id: string;
  readonly name: string;
  readonly size: number;
  readonly content_type: string;
}

export function isChatAttachment(value: unknown): value is ChatAttachment {
  return record(value) && typeof value.id === "string" && UUID.test(value.id) &&
    typeof value.name === "string" && value.name.length > 0 &&
    typeof value.size === "number" && Number.isSafeInteger(value.size) && value.size > 0 &&
    value.size <= OWNER_FILE_LIMIT && typeof value.content_type === "string";
}

export function isBrowserSendId(value: unknown): value is string {
  return typeof value === "string" && value.startsWith("web-send:") && UUID.test(value.slice("web-send:".length));
}
