# Panel navigation history

The selected home view is in the URL (`?agent_id=<agent>` or `?new=1`), while the
workspace file open in the Workbench lives in browser `history.state` under
`meivaWorkspaceFile` — keeping the address bar clean while preserving native
Back/Forward traversal and same-tab reload recovery.

Selecting an agent is a history entry: two agents selected in a row read as
A -> B, so browser Back opens A again and Forward returns to B. `?agent_id=`
stays the source of truth and a `popstate` traversal writes the selected agent
back into the store instead of pushing the entry it just restored; only a change
between two selected agents pushes, because the agent the app opens on rewrites
its own entry in place and must not leave a duplicate behind it. A traversal that
changes the view closes the mobile sidebar drawer, as choosing an agent in it does,
so the view it opened is not left covered. External links keep opening in a new tab.

The New Agent view has its own address, `?new=1`, with no `agent_id` (a sidebar `+`
that leaves the previous `agent_id` behind makes a reload reopen that agent). The center pane
shows either a conversation or New Agent, never both, so opening New Agent drops the selected
conversation and selecting any conversation leaves New Agent; an address carrying both parameters
is the conversation. Entering and leaving New Agent are history entries like switching agents: the
sidebar `+` pushes `?new=1`, and selecting an agent or creating one from it pushes that agent's
`?agent_id=`, so Back and Forward move between New Agent and the conversations around it. A reload
of `?new=1` opens New Agent instead of the remembered or first live conversation, and the login
redirect carries `?new=1` the way it carries `agent_id`.

The original Chat uses the same `agent_id` query parameter for two address
forms. A legacy link keeps its canonical positive decimal alias. A current
Agent link uses its lowercase canonical UUIDv7. The browser preserves each form
through login, reload, selection and traversal. An invalid or repeated address
does not select a remembered conversation. Numeric IDs pass only to legacy
reads. A UUID opens a live conversation only when the authorized live roster
contains that exact UUID. The sidebar does not infer an alias or grant action
permissions from a row's presence.

A workspace file or directory open in the Workbench is stored in the current history entry's
`history.state.meivaWorkspaceFile` (`{ scope, path, lineRange?, sourceItemId?, via?, kind? }`),
leaving the URL untouched:

- **Opening.** Opening a file, from the panel, a conversation message or a link inside another file,
  pushes a history entry on the same URL carrying that entry's own cloned `history.state` (preserving
  any router fields on it). Opening a different line range or source inside the same tab replaces
  the current entry instead of stacking duplicates.
- **Browser Back and Forward.** These trigger `popstate`, restoring the file stored on the target
  entry (or returning to `to_user.md` / `Files` when that entry has no `meivaWorkspaceFile`).
- **Reload.** Reloading the current browser tab preserves `history.state` and restores the active
  file for the matching agent scope.
- **Closing a tab.** Closing the active tab replaces the current entry with the previous open tab
  (or clears `meivaWorkspaceFile` when closing the last tab). Closing an inactive tab updates only
  the in-memory tab strip.
- **Switching agents.** `useConversationSelection` clears `meivaWorkspaceFile` on the new entry it
  pushes or replaces while leaving earlier history entries untouched, so navigating Back from Agent
  B to Agent A restores the file that was open in Agent A.
- **Panel controls.** The panel has no Back or Home of its own. Its first tab, the to-user document,
  is home, and returning to it pushes an entry with `meivaWorkspaceFile` removed.

`useLiveWorkspaceTabs` (`ui/web/src/app/live-conversation/workspace-tabs.ts`) is the binding between
the panel's tabs and `history.state`, and `useConversationSelection`
(`ui/web/src/lib/agents/use-conversation-selection.ts`) owns `?agent_id=` / `?new=1` and clears
`meivaWorkspaceFile` on view changes.
