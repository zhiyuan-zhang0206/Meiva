# Panel navigation history

The panel's reading position is the URL, not component state:
`?agent_id=<agent>&file=<name>&file=<name>` is the chain from `to_user.md` to
the document on screen. An element is the file's readable name — from the
workspace root, or absolute for a file outside it — and keeps its `/` in the
address bar, so a copied link says which file it opens instead of carrying a
digest. Every in-app navigation — a linked Markdown document,
or the home control — pushes a history entry, so browser Back returns to the
previous document instead of leaving the app and Forward returns to the one just
opened. A reload or a shared link restores the same chain.

`popstate` is the only way a traversal reaches the component: it re-reads the
chain from the location, so the view and the address bar cannot disagree. The
panel's own Back control follows the same semantics — it calls `history.back()`
for an entry this panel pushed (the entry's history state carries the marker) and
otherwise rewrites the current entry to the parent, because a deep link has no
in-app entry to return to. Selecting another agent drops the previous chain; it
belongs to the agent that was open. Selecting an agent is itself a history
entry: two agents selected in a row read as A -> B, so
browser Back opens A again and Forward returns to B. `?agent_id=` stays the
source of truth and a `popstate` traversal writes the selected agent back into
the store instead of pushing the entry it just restored; only a change between
two selected agents pushes, because the agent the app opens on rewrites its own
entry in place and must not leave a duplicate behind it. External links keep opening in a new tab and
non-Markdown resources keep their own document.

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

A link from before the panel had tabs carries a to-user chain (`?agent_id=…&file=…&file=…`). It
opens the chain's last file as a tab; the panel's next navigation writes the entry with `view`.

A file open in the viewer is in the URL:
`&view=<path>&view_agent=<machine>&lines=<range>`. The conversation is `agent_id`; `view_agent` is
the agent whose machine reads a path outside every workspace, normally the same agent, another one
when the address bar browsed up from another agent's workspace.

- **Opening.** Opening a file, from the panel, a conversation message or a link inside another file,
  pushes an entry. During a pending switch, opening a file from the conversation still on screen
  selects that conversation and records it in the file's history entry. Only a new line range in
  the same file within the current conversation replaces the entry.
- **Browser Back and Forward.** These move between viewed files and back to the document.
- **Panel controls.** The panel has no Back or Home of its own. Its first tab, the to-user document,
  is home, and selecting a tab is an entry like opening a file.
- **Closing the panel.** Closing drops the file from the current entry.
- **Opening a link.** A reloaded or shared address opens the same file.
- **Switching agents.** Selecting another agent drops the file, as it drops the chain.

`useWorkspaceFileHistory` (mounted once by the home view) is the binding between the viewer's store
and the page history.
