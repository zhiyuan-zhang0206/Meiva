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

// meiva:note
// The home page shows one of two things, and its address says which: `?agent_id=<address>` is a
// conversation, `?new=1` is the New Agent view. An address that names a conversation is a
// conversation even if it also carries `new`, so the two never compete for the same entry.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
export const NEW_AGENT_PARAM = "new";
export const NEW_AGENT_VALUE = "1";

export function readsNewAgent(search: string): boolean {
  const params = new URLSearchParams(search);
  const values = params.getAll(NEW_AGENT_PARAM);
  return !params.has("agent_id") && values.length === 1 && values[0] === NEW_AGENT_VALUE;
}

// meiva:note
// The home address a login detour carries and restores: the conversation (an invalid one stays an
// empty `agent_id`, so it still opens nothing instead of a remembered agent), the New Agent view,
// or nothing.
export type HomeSearch = "" | `?${typeof NEW_AGENT_PARAM}=${typeof NEW_AGENT_VALUE}` | `?agent_id=${string}`;

export function homeLoginSearch(search: string): HomeSearch {
  if (new URLSearchParams(search).has("agent_id")) {
    const address = readConversationAddress(search);
    return `?agent_id=${address === null ? "" : String(address)}`;
  }
  return readsNewAgent(search) ? `?${NEW_AGENT_PARAM}=${NEW_AGENT_VALUE}` : "";
}
