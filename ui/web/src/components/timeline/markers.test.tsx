// Marker classification, the harness switch body, and silent-marker rules.

import { describe, expect, it } from "vitest";

import { NOTE_TAGS } from "@/lib/contracts/constants-generated";

import { harnessSwitchBody } from "./markers";
import { classifyMarker, isSilentMarker } from "./model/marker-classify";

describe("classifyMarker", () => {
  it("splits known sources and payload prefixes into typed card families", () => {
    expect(classifyMarker("lifecycle_resurrect")).toEqual({
      kind: "lifecycle",
      tag: "lifecycle_resurrect",
    });
    expect(classifyMarker("agent_memory")).toEqual({ kind: "memory" });
    expect(classifyMarker("background_task", "status:done")).toEqual({ kind: "background_task" });
    expect(classifyMarker("task-notification", "status:done")).toEqual({ kind: "background_task" });
    expect(classifyMarker("timezone")).toEqual({ kind: "note" });
    expect(classifyMarker("scheduled_wake", "status:woke")).toEqual({ kind: "system_notice" });
    expect(classifyMarker("queued_input_revived", "status:revived")).toEqual({ kind: "system_notice" });
    expect(classifyMarker(null, "status:retrying")).toEqual({ kind: "system_notice" });
    expect(classifyMarker(null, "error:boom")).toEqual({ kind: "error" });
  });

  it("gives the harness switch block its own card", () => {
    expect(classifyMarker("harness_switch", "Switched harness: meiva -> codex")).toEqual({
      kind: "harness_switch",
      transition: { from: "meiva", to: "codex" },
    });
    expect(
      classifyMarker("harness_switch", "[Harness switched from 'antigravity' to 'claude_code' by yourself]\nreason"),
    ).toEqual({ kind: "harness_switch", transition: { from: "antigravity", to: "claude_code" } });
    expect(classifyMarker("harness_switch", "Switched harness")).toEqual({ kind: "harness_switch", transition: null });
    expect(isSilentMarker("harness_switch", "cancelled")).toBe(false);
  });

  it("maps the Host's turn status sources to the interrupt and error cards", () => {
    expect(classifyMarker("status:interrupted", "Turn interrupted.")).toEqual({
      kind: "lifecycle",
      tag: "lifecycle_interrupt",
    });
    expect(classifyMarker("status:failed", "Turn failed.")).toEqual({ kind: "error" });
  });

  it("treats any other source as a plain note", () => {
    expect(classifyMarker(null)).toEqual({ kind: "note" });
    expect(classifyMarker("tag_from_a_newer_server")).toEqual({ kind: "note" });
    expect(classifyMarker("tag_from_a_newer_server", "plain body")).toEqual({ kind: "note" });
  });
});

describe("harnessSwitchBody", () => {
  it("names both harnesses by display name and keeps the model and reason", () => {
    expect(
      harnessSwitchBody("Switched harness: antigravity -> claude_code (claude-opus-5-5)\n\nMove to Claude Code."),
    ).toBe("Switched harness: Antigravity → Claude Code (claude-opus-5-5)\n\nMove to Claude Code.");
    expect(harnessSwitchBody("[Harness switched from 'meiva' to 'codex' by yourself]\nreason")).toBe(
      "Switched harness: Meiva → Codex by yourself\nreason",
    );
  });

  it("leaves a payload without named harnesses as it is", () => {
    expect(harnessSwitchBody("Switched harness")).toBe("Switched harness");
    expect(harnessSwitchBody("Switched harness to codex")).toBe("Switched harness to codex");
  });
});

describe("isSilentMarker", () => {
  it("silences nothing in the NoteTag vocabulary", () => {
    expect(NOTE_TAGS.filter((tag) => isSilentMarker(tag, "body"))).toEqual([]);
  });

  it("judges a source outside the vocabulary by its payload", () => {
    expect(isSilentMarker(null, "compact_done")).toBe(true);
    expect(isSilentMarker(null, "compact_request:abc")).toBe(true);
    expect(isSilentMarker(null, "status:Cancellation requested.")).toBe(true);
    expect(isSilentMarker("tag_from_a_newer_server", "cancelled")).toBe(true);
    expect(isSilentMarker(null, "error:boom")).toBe(false);
  });

  it("preserves archived notes when the payload resembles ephemeral bookkeeping", () => {
    expect(classifyMarker("task", "cancelled")).toEqual({ kind: "note" });
    expect(isSilentMarker("task", "cancelled")).toBe(false);
  });

  it("never silences a known note by a payload that happens to match", () => {
    expect(isSilentMarker("heartbeat", "cancelled")).toBe(false);
  });
});
