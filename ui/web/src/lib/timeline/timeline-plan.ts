import type { BackendTimelineItem } from "../contracts/types";
import {
  isReattachedTimelineContext,
  isSyntheticEpochItemId,
  parseEpochItemId,
  parseItemIdParts,
  standingHeadNoteIds,
} from "../fold";

// meiva:note
// Who asked for an older page. Only the reader's own request — a scroll into
// the runway or the keyboard control — presents the loading strip above the messages; the
// two automatic fills (the cold first-viewport fill, compact-history retention)
// read history nobody pulled for, and presenting them showed a ring the reader
// never triggered.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/history-paging.md
export type OlderLoadOrigin = "reader" | "background";

export function findOldestTimelineCursor(
  items: readonly BackendTimelineItem[],
): BackendTimelineItem | undefined {
  const headNoteIds = standingHeadNoteIds(items);
  const isRealCursor = (it: BackendTimelineItem): boolean => {
    if (it.runtimeSeq !== undefined) return true;
    if (isSyntheticEpochItemId(it.item_id)) return true;
    const parts = parseItemIdParts(parseEpochItemId(it.item_id)?.local ?? it.item_id);
    if (parts === null) return false;
    if (headNoteIds.has(it.item_id)) return false;
    return (
      !isReattachedTimelineContext(it) ||
      (parts.rank > 0 && it.kind === "system_note" && it.note_type === "compact_summary")
    );
  };
  let oldest = items.find(isRealCursor);
  oldest ??= items.find((it, idx) => {
    if (it.kind !== "system_note" || it.note_type !== "compact_summary") return false;
    if (parseItemIdParts(it.item_id)?.rank !== 0) return false;
    return items
      .slice(0, idx)
      .every((prev) => isReattachedTimelineContext(prev) || headNoteIds.has(prev.item_id));
  });
  return oldest;
}
