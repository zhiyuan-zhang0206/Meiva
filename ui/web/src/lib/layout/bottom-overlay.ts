/** How far the composer dock rises above the slot that reserves its space in the timeline. */
export function overlayHeight(dock: { readonly offsetHeight: number }, slot: { readonly offsetHeight: number }): number {
  return Math.max(0, Math.ceil(dock.offsetHeight - slot.offsetHeight));
}
