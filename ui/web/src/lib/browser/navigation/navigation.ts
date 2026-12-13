// meiva:note
// Where the app is, and the two moves its surfaces make. A component reads this value instead of
// importing the router, so a redirect or a jump is a call on a value a test hands in — `push` adds
// a history entry, `replace` does not, and `pathname()` answers the address the current render was
// decided on.
//
// A destination is `next`'s `Route`, the type the router's own `push` accepts (typed routes are on),
// so a caller writes the path it means and the checker holds it to a route the app has.
//
// This package sits under `lib/browser/` as a capacity compromise, not as a claim that the app's
// routing belongs to the browser: `lib/` is at its twenty-entry cap, so a `lib/navigation/` package
// would be refused by the structure lint. The two values stay unrelated — `Browser.navigation` is
// the page's history object, `AppNavigation` is the app router, and neither is built from the other.
// If `lib/` is ever regrouped around a routing layer of its own, this package moves there.
// meiva:link ui/web/src/docs/frontend-state/browser-port.md
import type { Route } from "next";
import { isAgentUuid, type ConversationAddress } from "../../contracts/types";

export interface AppNavigation {
  pathname(): string;
  push(href: Route): void;
  replace(href: Route): void;
}

export function parseConversationAddress(raw: string | null): ConversationAddress | null {
  if (isAgentUuid(raw)) return raw;
  if (raw === null || !/^[1-9][0-9]*$/.test(raw)) return null;
  const alias = Number(raw);
  return Number.isSafeInteger(alias) && String(alias) === raw ? alias : null;
}

export function readConversationAddress(search: string): ConversationAddress | null {
  const values = new URLSearchParams(search).getAll("agent_id");
  return values.length === 1 ? parseConversationAddress(values[0] ?? null) : null;
}

export function conversationLoginParameter(search: string): string | null {
  if (!new URLSearchParams(search).has("agent_id")) return null;
  const address = readConversationAddress(search);
  return address === null ? "" : String(address);
}
