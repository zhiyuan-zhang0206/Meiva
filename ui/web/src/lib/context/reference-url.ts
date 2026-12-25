// meiva:note
// A workspace file path keeps its `/` separators readable when passed to workspace APIs or nested
// relative URLs. Form encoding would write the separators as `%2F` and undo that, so only
// characters a query string cannot carry are escaped.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
export function encodeFile(value: string): string {
  return encodeURIComponent(value).replace(/%2F/gi, "/");
}
