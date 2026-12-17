// meiva:note
// A workspace file open in the panel is part of the address (user ruling 2026-11-20: the browser's
// Back and Forward move between viewed files): `view` names the file and `lines` its line range.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
export const VIEW_PARAM = "view";
export const VIEW_LINES_PARAM = "lines";

// meiva:note
// A file keeps its readable name in the address bar. Form encoding would write the separators as
// `%2F` and undo that, so a file keeps its `/` and only what a query string cannot carry is escaped.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
export function encodeFile(value: string): string {
  return encodeURIComponent(value).replace(/%2F/gi, "/");
}
