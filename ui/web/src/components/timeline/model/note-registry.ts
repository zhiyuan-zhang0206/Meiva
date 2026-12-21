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
  readonly senderBadge: string | null;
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

export function lookupNoteDescriptor(
  noteType: string | null | undefined,
  noteHarness: string | null | undefined,
): HarnessNoteDescriptorWire {
  if (!noteType) return TIMELINE_NOTE_REGISTRY.default;
  if (noteHarness && isHarnessKey(noteHarness)) {
    const byType = TIMELINE_NOTE_REGISTRY.harnesses[noteHarness] as Readonly<
      Record<string, HarnessNoteDescriptorWire>
    >;
    if (Object.hasOwn(byType, noteType)) {
      return byType[noteType];
    }
  }
  if (isCoreKey(noteType)) {
    return TIMELINE_NOTE_REGISTRY.core[noteType];
  }
  return TIMELINE_NOTE_REGISTRY.default;
}

export function peerSenderBadge(item: BackendTimelineItem): string | null {
  if (item.note_type !== "peer_message") return null;
  const trimmed = item.input_sender_label?.trim();
  const label = trimmed !== undefined && trimmed.length > 0 ? trimmed : null;
  const alias = item.input_sender_alias ? `#${item.input_sender_alias}` : null;
  if (label && alias) return `${label} (${alias})`;
  if (label) return label;
  if (alias) return `Agent ${alias}`;
  return item.source ?? null;
}

export function resolveSystemNoteVisual(item: BackendTimelineItem): ResolvedNoteVisual {
  const descriptor = lookupNoteDescriptor(item.note_type, item.note_harness);
  const icon = NOTE_ICONS[descriptor.icon] ?? StickyNote;
  const senderBadge = peerSenderBadge(item);
  const title = senderBadge ? `${descriptor.label} · ${senderBadge}` : descriptor.label;
  return { descriptor, icon, title, senderBadge };
}
