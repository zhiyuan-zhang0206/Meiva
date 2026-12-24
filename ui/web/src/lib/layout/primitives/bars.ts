import type { CSSProperties } from "react";

export const BAR_HEIGHT_PX = 44;
export const BAR_STICKY_TOP_GAP_PX = 8;
// meiva:note
// Tailwind reads class names from the source text, so a class cannot be built from the numbers
// above. The root element publishes them as custom properties and every class reads those.
export const BAR_SIZE_STYLE: CSSProperties & Record<`--${string}`, string> = {
  "--bar-height": `${BAR_HEIGHT_PX}px`,
  "--bar-clearance": `${BAR_HEIGHT_PX + BAR_STICKY_TOP_GAP_PX}px`,
};
export const BAR_HEIGHT_CLASS = "h-[var(--bar-height)]";
export const BAR_STICKY_TOP_CLASS = "top-[var(--bar-clearance)]";
export const BAR_STICKY_TOP_MASK_CLASS =
  "before:pointer-events-none before:absolute before:inset-x-0 before:-top-2 before:h-2 before:bg-background";
export const BAR_DIVIDER_CLASS =
  "after:pointer-events-none after:absolute after:inset-x-1 after:bottom-0 after:h-px after:bg-border";

// meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
export const COLUMN_TITLE_BAR_CLASS = `relative ${BAR_HEIGHT_CLASS} ${BAR_DIVIDER_CLASS}`;
