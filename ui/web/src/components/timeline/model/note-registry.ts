import {
  Archive,
  Clock,
  Cog,
  Info,
  MessageCircleCheck,
  MessagesSquare,
  Minimize2,
  Paperclip,
  StickyNote,
  type LucideIcon,
} from "lucide-react";

import { TIMELINE_NOTE_REGISTRY } from "@/lib/contracts/constants-generated";
import type { BackendTimelineItem, HarnessNoteDescriptorWire } from "@/lib/contracts/types";
import { AGENT_PREFIX, agentSenderName, type SenderRoster } from "@/lib/format/inbound-source";

const NOTE_ICONS: Readonly<Record<string, LucideIcon>> = {
  "messages-square": MessagesSquare,
  "message-circle-check": MessageCircleCheck,
  info: Info,
  paperclip: Paperclip,
  archive: Archive,
  clock: Clock,
  "minimize-2": Minimize2,
  cog: Cog,
  "sticky-note": StickyNote,
};

export interface ResolvedNoteVisual {
  readonly descriptor: HarnessNoteDescriptorWire;
  readonly icon: LucideIcon;
  readonly title: string;
}

function isHarnessKey(
  value: string,
): value is keyof typeof TIMELINE_NOTE_REGISTRY.harnesses {
  return Object.hasOwn(TIMELINE_NOTE_REGISTRY.harnesses, value);
}

function isCoreKey(
  value: string,
): value is keyof typeof TIMELINE_NOTE_REGISTRY.core {
  return Object.hasOwn(TIMELINE_NOTE_REGISTRY.core, value);
}

const HARNESS_NOTE_REGISTRY: Readonly<
  Record<string, Readonly<Record<string, HarnessNoteDescriptorWire>>>
> = TIMELINE_NOTE_REGISTRY.harnesses;

export function lookupNoteDescriptor(
  noteType: string | null | undefined,
  noteHarness: string | null | undefined,
): HarnessNoteDescriptorWire {
  if (!noteType) return TIMELINE_NOTE_REGISTRY.default;
  if (noteHarness && isHarnessKey(noteHarness)) {
    const byType = HARNESS_NOTE_REGISTRY[noteHarness];
    if (Object.hasOwn(byType, noteType)) {
      return byType[noteType];
    }
  }
  if (isCoreKey(noteType)) {
    return TIMELINE_NOTE_REGISTRY.core[noteType];
  }
  return TIMELINE_NOTE_REGISTRY.default;
}

function peerSenderName(item: BackendTimelineItem, roster?: SenderRoster): string | null {
  if (item.note_type !== "peer_message") return null;
  if (item.source?.startsWith(AGENT_PREFIX)) {
    return agentSenderName(item.source, roster, item.input_sender_alias);
  }
  return item.source ?? null;
}

export function resolveSystemNoteVisual(item: BackendTimelineItem, roster?: SenderRoster): ResolvedNoteVisual {
  const descriptor = lookupNoteDescriptor(item.note_type, item.note_harness);
  const icon = NOTE_ICONS[descriptor.icon] ?? StickyNote;
  const sender = peerSenderName(item, roster);
  const title = sender ? `${descriptor.label} · ${sender}` : descriptor.label;
  return { descriptor, icon, title };
}
