import type { OngoingDocument } from "../../contracts/types";
import { ApiError } from "../gateway/plans";

export type FrozenContextKind = "to-user" | "ongoing";

export function frozenContextUnavailable(status = 503, retryable = false) {
  return new ApiError(status, "Frozen context is unavailable.", {
    code: "frozen_context_unavailable", retryable,
  });
}

export function readFrozenContext(value: unknown): OngoingDocument {
  if (typeof value !== "object" || value === null || !("state" in value)) {
    throw frozenContextUnavailable(502);
  }
  if (value.state === "unavailable") throw frozenContextUnavailable();
  if (!("modified_at" in value) || !("version" in value)) throw frozenContextUnavailable(502);
  const { modified_at, version } = value;
  if (modified_at !== null && (typeof modified_at !== "string" || !Number.isFinite(Date.parse(modified_at)))) {
    throw frozenContextUnavailable(502);
  }
  if (version !== null && (typeof version !== "string" || !/^[0-9a-f]{64}$/.test(version))) {
    throw frozenContextUnavailable(502);
  }
  if (value.state === "empty") {
    if ("content" in value && value.content !== null) throw frozenContextUnavailable(502);
    return { content: null, modified_at, version };
  }
  if (value.state !== "ready" || !("content" in value) || typeof value.content !== "string" ||
      value.content.trim().length === 0 || version === null) {
    throw frozenContextUnavailable(502);
  }
  return { content: value.content, modified_at, version };
}
