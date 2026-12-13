# Shared user context

The home page displays the selected agent's workspace document beside its message
stream. Desktop gives the narrow agent tree 16% by default, then divides messages
and the shared-context panel 4:3. The document is the panel's body and stays
present for every selected agent: a missing or empty document shows the empty
state and a legacy `to_user.html` shows the migration placeholder. Closing the
panel gives its width to the conversation until a reader opens it from the
header, a file, or an activity shortcut. `SharedContextPanel` and `InspectorPanel` are
imported statically so mode changes have no separate loading fallback.

The document's `ScrollArea` viewport owns reading-position capture and
restoration across Inspector mode changes. Its title bar stays outside that
viewport. Each agent's Shared context and Ongoing documents keep separate
positions while the sidebar is mounted. A document viewed for the first time
starts at the top. Within `[data-testid="document-content"]`,
`ChatMarkdown` uses the compact auxiliary scale (`13px / 21px` prose,
`15px / 14px / 13px / 12.5px` headings, `12px` code blocks and tables, and
`11.5px` inline code), subordinate to the `15px` conversation column.

Pending questions belong above the conversation composer, with one collapsed
queue row and answers expanding over the timeline. Their forms, draft lifecycle
and suggestion acceptance have their own node:
[Conversation question queue](questions.md).

The inspector is a mode over the right column, not a peer tab: the magnifier at
the end of the document bar switches the column to the inspector and the same
pressed button is the way out. What the mode keeps mounted, what the bar carries,
and how the narrow reading view and its own scrollbar behave have their own node:
[Inspector mode](inspector-mode/inspector-mode.md).

`["to-user", agentId]` owns the root document snapshot. Linked Markdown uses
that query-key prefix followed by its file chain. The home-machine ops
server reads `to_user.md`; there is no format setting, HTML frame, publication
registry or database content copy. `ChatMarkdown` owns typography, GFM, CJK
behavior and safe links for both conversation and document surfaces. The document
explicitly skips raw HTML. External links open in a new tab; linked Markdown
opens in the panel and is pushed into browser history (`?agent_id=…&file=…`),
so Back and Forward walk the same chain and a reload or a shared link restores
it; [panel navigation history](../navigation-history.md)
owns that contract. Other files open or download through the authenticated gateway resource
endpoint.

The document response maps Markdown link/image destinations to readable file names.
The backend parses Markdown with markdown-it-py, including reference-style links;
code fences and raw HTML do not expose resources. Relative paths resolve from
the containing Markdown file, absolute paths and `~/` paths resolve on the
agent's home machine. `file:` URIs with an empty or localhost authority work too.
Root-relative paths denote local files; use a full HTTP(S) URL for a web route.
There is no required assets directory, file copy or agent-owned HTTP server.

The browser submits only a chain of file names. Every read traverses that
chain again from `to_user.md`, checking each link in the current parent document.
Deleted references stop resolving. Symlinked resources resolve to regular files;
the root document and workspace reject symlinks. Filesystem access runs under
the runner's OS identity. External URLs are never fetched by this resolver.

`POST /to-user/resource` on the existing authenticated ops listener transports
bounded binary bytes, using the ops worker pool, admission and shutdown accounting.
The gateway authenticates the user and isolates evaluation readers before resolving
the owner machine. Both ends enforce the configured per-resource bound
(`settings.to_user.max_resource_bytes`, 64 MiB by default). The current transport
buffers a bounded resource; it does not support ranges or large media streaming.
Markdown stays capped by the configured `settings.to_user` limits — 1 MiB per
document, 1024 local references and 16 linked-document hops by default. The
response that serves those files returns HTML as an attachment under the passive
CSP without script permission. The workspace viewer renders only Markdown, images
and videos; HTML and HTM open as source code, and other binary files offer download.
Each file the viewer opens is a browser history entry, so Back and Forward move
between viewed files ([panel navigation history](../navigation-history.md)).

The panel is a file viewer (user rulings 2026-11-20 and 2026-11-21; decision record
`docs/decisions/frontend/documents/2026-11-21-shared-context-file-viewer.md`):

- **One bar of tabs and controls.** The bar has the conversation header's height, so their rules
  meet in one line.
  - The to-user document is the first, permanent tab, and it is the panel's home. Every linked or
    picked file, Markdown documents included, is a closable tab. The tab list lives for the browser
    tab's lifetime.
  - On the right sit fill the page, the inspector toggle, and collapse.
  - There is no Home, Back or Refresh button: Back and Forward are the browser's.
- **Auto-refresh.** The file on show is re-read every 10 s while the page is visible; media are not.
- **Picking a file.** The side panel has an address bar (user rulings 2026-11-21).
  - **Its root.** The root is the workspace the file lies in, otherwise the home directory (`~`),
    otherwise the machine's root (`/`), each shown by its real path (a workspace as its directory,
    never as an agent number). The gateway reports the root with each file and listing, and the
    path shows once it has.
  - **Folder drop-downs.** The path reads as one, `/` between its parts (no arrows, user ruling
    2026-11-21). Clicking a part drops down that folder's entries, so the file's own folder lists its
    neighbours. In the list a folder opens in place and a file opens as a tab. The bar reads from the machine of the file on show, and
    a file opened from it keeps that machine, even above another agent's workspace.
  - **Editing.** Clicking the bar's empty end turns it into a text field holding the path, selected.
    Enter opens what was typed: a folder opens its drop-down, a file opens as a tab. Escape gives up.
    The bar keeps one height either way, and its rule is the panel's inset divider. On deep paths or
    narrow panels, ancestor segments share one shrinking horizontal track weighted by excess length
    (keeping short `<= 5`-char folders intact and enforcing readable truncation floors with native
    `title` tooltips) before the file name gives up width (bounded to 55% of the track); if a very
    narrow panel still overflows, the ancestor track scrolls to the folders nearest the file with a
    soft left fade, while the outer bar stays unclipped for drop-downs and reserves a minimum click
    target for editing.
  - **Full page.** Once the viewer fills the page, the tree takes the address bar's place on the
    left. The tree's root takes another agent's number to browse that agent's workspace.
- **Reach.** What the viewer may read is `settings.to_user.file_access`: `all` (the default) lets it
  read any file on the machine; `workspaces` limits it to agent workspaces and the agent's working
  directory (decision record `docs/decisions/frontend/documents/2026-11-21-file-viewer-reach.md`).
- **Width.** The panel can be dragged far to the left. The conversation keeps a 280 px minimum.
- **Fill the page.** On desktop the viewer can take the conversation's place; the sidebar stays.
- **What renders in place.** Markdown, images, video, audio, PDF (the browser's viewer) and source
  code with line ranges. Other binary files offer a download.
- **Labels.** File names show without a type icon.
- **Linked files.** A file the to-user document links to opens like any other file, under the same
  reach.
Normal Markdown links are directly clickable in conversation messages and `to_user.md`;
explicit `.meiva/workspaces/<id>/...` references keep the viewer attached to the
active conversation's panel while routing content/raw reads and nested relative
Markdown links or images to `<id>`'s workspace across machines.

One shallow scanner per ops process polls numeric workspace roots and only their
immediate `to_user.md` and `ongoing.md` targets, on a worker thread. Creation,
atomic replacement and deletion broadcast the corresponding `to_user_changed`
or `ongoing_changed` event. The global fold invalidates the affected agent's
document query and refreshes both document queries on reconnect or when a
runner announces a workspace panel resync after startup. Refresh and
focus recheck the shared document's referenced file stamps so same-name
attachment replacements receive new versioned URLs even without a body edit.

The fixed **Ongoing** tab opens the agent's optional workspace-root
`ongoing.md` using the panel's existing file history. It renders the written
Markdown and shows a muted dot while the document contains text. Missing or
blank files show **No ongoing items**. Agents can use its `## Doing` and
`## Waiting` sections to keep current work and its dependencies in view.

Agent workspaces seed an empty `to_user.md` at boot, so the panel surface exists
from the agent's first turn; until the agent writes, the document area shows its
empty state (or the legacy placeholder), never nothing. An existing legacy `to_user.html` is preserved and
reported as awaiting conversion, never rendered. Agent workspace guidance tells
agents to rewrite their current shared context into Markdown. Removed stored
format pins are ignored by the existing config-pin resolver.

In the frozen Chat shell, Ongoing uses only the original owner's verified
`ongoing.md` bound to the selected Agent and manifest. The tab and browser
history still open that document. The path bar shows its name and verified
modification time. The frozen viewer can follow in-document links and does
not request embedded images or browse other workspace files. Only a verified
missing or blank file shows **No ongoing items**. If the manifest changes, reload
before reading the document again.

A failed refresh keeps the previous document visible with a stale snapshot
notice and clears the Ongoing content indicator until a successful read. A
failed initial read shows the error in the document area. Files must remain
available on their source machine.
This is not an offline document store or an archival snapshot.

On desktop the home page mounts the panel for every selected agent (the document
area owns its empty and legacy states); on narrow viewports the header's To user
action opens the same panel as the reading view.

## Frozen Chat documents

The original Shared context panel opens the selected archived Agent's
`to_user.md` through the same-origin, manifest-pinned context endpoint.
This client accepts only the Agent's signed numeric alias and the fixed
document kind. Ready Markdown and verified empty documents retain the
published modification time and version. Missing or unavailable custody
is displayed as unavailable. The archived read does not grant workspace
paths, attachment fetches or a write capability.
