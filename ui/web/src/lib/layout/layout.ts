// Shared layout contract for the Meiva frontend — the single source of
// truth for the persistent-bar geometry and the layout primitives.
//
// Components import the PRIMITIVES (FLEX / MIN_W_0 / …) instead of writing these
// classes by hand — eslint-rules/layout-primitive.mjs forbids raw writes, so a
// layout redesign becomes "change one primitive's value" and every consumer
// follows.
//
// Why these six classes are "contract" material (not ordinary utilities):
// each one has broken the mobile layout as a real P0 — one (missing
// display:flex → timeline could not scroll vertically) and another (missing
// min-w-0 → 312px unreachable right clip on 390px) are the same flex-item
// contract failing on two axes. jsdom cannot measure layout, so the
// classes are the jsdom half of the two-layer defense and must stay
// written in one place.

export {
  BAR_DIVIDER_CLASS,
  BAR_HEIGHT_CLASS,
  BAR_HEIGHT_PX,
  BAR_SIZE_STYLE,
  BAR_STICKY_TOP_CLASS,
  BAR_STICKY_TOP_GAP_PX,
  BAR_STICKY_TOP_MASK_CLASS,
  COLUMN_TITLE_BAR_CLASS,
} from "./primitives/bars";
export { ICON_SIZE_CLASS } from "./primitives/icons";
export {
  FLEX,
  FLEX_1,
  FLEX_COL,
  MIN_H_0,
  MIN_W_0,
  OVERFLOW_HIDDEN,
} from "./primitives/flex";

// The type of a human message, the same while it is written (the composer) and once it is sent (the
// bubble). Coarse pointers keep 16px in the composer: WebKit zooms the page on focus below that.
export const HUMAN_MESSAGE_TEXT_CLASS = "font-sans text-[15px] leading-[24px]";

// Top padding that clears the floating HeaderBar for content scrolling
// beneath it (timeline content column): the bar plus its breathing room.
export const BAR_CLEAR_TOP_PADDING_CLASS = "pt-[var(--bar-clearance)]";

// meiva:note
// Sticky top offset and ceiling mask for expanded secondary CardHeaders inside
// a TurnBlock: pins immediately below the sticky TurnBlock header (the bar clearance
// + measured `--turn-header-height`, defaulting to 0px outside a TurnBlock).
export const CARD_STICKY_TOP_CLASS =
  "top-[calc(var(--bar-clearance)+var(--turn-header-height,0px))]";
export const CARD_STICKY_TOP_MASK_CLASS =
  "before:pointer-events-none before:absolute before:inset-x-0 before:-top-1 before:h-1 before:bg-background";

// meiva:note
// Matches space-y-1 in work-block bodies for both inner and timeline row windows.
export const TIMELINE_TURN_ROW_GAP_PX = 4;

// meiva:note
// Pending answers overlay the conversation above its composer. Bound the inner
// viewport against the visible height, including an open on-screen keyboard;
// the ScrollArea root is auto-height and must not clip its unbounded viewport.
// meiva:link ui/web/src/docs/frontend-state/shared-context/questions.md
export const QUESTION_REGION_MAX_HEIGHT_CLASS =
  "max-h-[calc(var(--visual-viewport-height,100dvh)*0.45)]";
