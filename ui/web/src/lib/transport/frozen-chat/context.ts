import type { FrozenChatAgent, FrozenInspectorFacts, OngoingDocument } from "../../contracts/types";
import { ApiError } from "../gateway/plans";

export type FrozenContextKind = "to-user" | "ongoing" | "inspector";

export function frozenContextUnavailable(status = 503, retryable = false) {
  return new ApiError(status, "Frozen context is unavailable.", {
    code: "frozen_context_unavailable", retryable,
  });
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function optionalText(value: unknown): value is string | null | undefined {
  return value === undefined || value === null || typeof value === "string";
}

function optionalInstant(value: unknown): value is string | null | undefined {
  return optionalText(value) &&
    (value == null || (/T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value))));
}

export function readFrozenInspector(
  value: unknown, expected: FrozenChatAgent, manifest: string,
): FrozenInspectorFacts {
  if (!record(value)) throw frozenContextUnavailable(502);
  const row = value;
  const { spawned_at, llm_model, reasoning_effort } = row;
  if (row.state !== "ready" || row.agent !== expected.agent || row.alias !== expected.alias ||
      row.owner !== expected.owner || row.harness !== expected.harness || row.manifest_sha256 !== manifest ||
      !optionalInstant(spawned_at) || !optionalText(llm_model) || !optionalText(reasoning_effort)) {
    throw frozenContextUnavailable(502);
  }
  return {
    state: "ready", agent: expected.agent, alias: expected.alias, owner: expected.owner, harness: expected.harness,
    manifest_sha256: manifest, spawned_at, llm_model, reasoning_effort,
  };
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
