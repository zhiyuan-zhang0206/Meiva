# Shared user context

The home page displays the selected agent's workspace document inside the
Workbench beside the Conversation stream. Desktop gives the narrow Sidebar 16%
by default, then divides Conversation and Workbench 4:3. The document is the
Workbench's home tab and stays present for every selected agent: a missing or
empty document shows the empty state. Closing the Workbench gives its width to
the Conversation until a reader opens it from the header, a file, or an activity
shortcut. `SharedContextPanel` and `InspectorPanel` are imported statically so
mode changes have no separate loading fallback.

The document's `ScrollArea` viewport owns reading-position capture and
restoration across Inspector mode changes. Its title bar stays outside that
viewport. A document viewed for the first time starts at the top. Within
`[data-testid="document-content"]`,
`ChatMarkdown` uses the compact auxiliary scale (`13px / 21px` prose,
`15px / 14px / 13px / 12.5px` headings, `12px` code blocks and tables, and
`11.5px` inline code), subordinate to the `15px` conversation column.

Pending questions belong above the conversation composer, with one collapsed
queue row and answers expanding over the timeline. Their forms, draft lifecycle
and suggestion acceptance have their own node:
[Conversation question queue](questions.md).

The inspector is a mode over the Workbench, not a peer tab: the magnifier at
the end of the document bar switches the Workbench to the Inspector and the same
pressed button is the way out. What the mode keeps mounted, what the bar carries,
and how the narrow reading view and its own scrollbar behave have their own node:
[Inspector mode](inspector-mode/inspector-mode.md).

`["to-user", agentId]` owns the root document snapshot. Linked Markdown uses
that query-key prefix followed by its file chain. The home-machine ops
server reads `to_user.md`; there is no format setting, HTML frame, publication
registry or database content copy. `ChatMarkdown` owns typography, GFM, CJK
behavior and safe links for both conversation and document surfaces. The document
explicitly skips raw HTML. External links open in a new tab; linked Markdown
opens as a tab in the panel and is recorded in browser `history.state` (leaving
the URL clean), so Back and Forward move between opened files and a same-tab
reload restores the active file; [panel navigation history](../navigation-history.md)
owns that contract. Other files open or download through the authenticated `files` route.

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

Each resource is bounded by `settings.to_user.max_resource_bytes` (64 MiB by default).
The current transport buffers a bounded resource; it does not support ranges or large
media streaming.
Markdown stays capped by the configured `settings.to_user` limits — 1 MiB per
document, 1024 local references and 16 linked-document hops by default. The default response for those files returns HTML as an attachment under the
passive CSP without script permission. Adding `preview=1` (used by the workspace
viewer when no `#L...` line range is requested) serves `.html` / `.htm` inline
inside an opaque `null`-origin sandboxed iframe (`sandbox allow-scripts
allow-forms allow-popups allow-popups-to-escape-sandbox`, no `allow-same-origin`
or `allow-top-navigation`, `connect-src 'none'`, `frame-ancestors 'self'`) with a
distinct preview `ETag` and a streaming selection-bridge `<script>` appended
after the file bytes. The bridge relays only rendered selection text and
viewport coordinates via `postMessage`, and the parent validates `event.source
=== iframe.contentWindow` strictly before showing the shared `Quote selection`
popover. Downloads (`&download=1`) and non-HTML files serve raw unmodified bytes.
The workspace viewer renders Markdown, sandboxed HTML previews, images, video,
audio, PDF (the browser's viewer) and source code with line ranges; other binary
files offer a download. Selecting rendered content in `to_user.md`, Markdown
files, source code / plain text files (capturing `data-line-number` ranges and
fenced code blocks for non-`text` languages), or sandboxed HTML previews opens
the shared `Quote selection` popover (`components/quote/`) and attaches a
structured file quote (`kind: "file"`) to the composer. Clicking a file quote in
chat reopens that file (and highlights its line range) in the panel, or returns
to the `to_user.md` tab for unlinked `to_user.md` quotes.
Each file the viewer opens is a browser history entry, so Back and Forward move
between viewed files ([panel navigation history](../navigation-history.md)).

The panel is a file viewer (decision record
`docs/decisions/frontend/documents/2026-11-21-shared-context-file-viewer.md`):

- **One bar of tabs and controls.** The bar has the conversation header's height, so their rules
  meet in one line.
  - The to-user document is the first, permanent tab, and it is the panel's home. Every linked or
    picked file, Markdown documents included, is a closable tab. The tab list lives for the browser
    tab's lifetime.
  - Tabs scroll horizontally inside a scrollbar-free overflow container with vertical-wheel-to-horizontal
    scrolling, and opening or selecting a tab automatically scrolls the active tab into view.
  - On the right sit fill the page, the inspector toggle, and collapse.
  - There is no Home or Back button in the tab bar: Back and Forward are the browser's. Manual
    Refresh sits in the path bar beneath it.
- **Auto-refresh.** The Agent's Host watches the file or to-user document on show and reports its
  changes on the conversation's stream
  ([data flow](../../frontend-data-flow/frontend-data-flow.md#selected-conversation-stream)); the
  page then reads it again, never two reads of one file at once and at least a second apart.
  Only a file whose read succeeded or said it is missing is named, within the Host's limits, since
  the Host refuses the whole stream otherwise. Media are not watched. An SVG is, until its image
  fails to load; then the reason stays on show until Refresh. Without a stream nothing updates; a
  new one reads again.
- **Split layout and resizable file tree.** The file view sits on the left and the workspace file tree
  on the right (with a `border-l` divider). `Files` with no file open always shows the tree beside
  `Select a file to view`. Beside a file on show, and beside the document while maximized, the
  tree stays as the reader has it: picking a file in the Workbench leaves it as it is on screen, a tab
  leaves it as it was, and the path bar's toggle icon opens or closes it. A link in the Conversation
  folds it away, so that file has the full width. On desktop, dragging the hairline divider between the file view and
  tree (or pressing arrow keys while focused on it) resizes the tree width within `160 px`–`480 px`
  (capped at `55%` of the Workbench width) and persists the choice per browser
  (`meiva.home.fileTreeWidth`). On mobile viewports, `Files` shows the tree full-width, and the tree
  opened over a file is a right-side overlay drawer that opening a file closes.
- **Directory caching and preloading.** Directory listings share a two-minute `staleTime` cache
  across the tree and breadcrumb dropdowns (`["workspace-dir", scope, path]`, `gcTime` 10 minutes,
  no window-focus refetch jitter). Loading a folder prefetches its immediate child directories
  (bounded concurrency, capped at 10 children), opening a nested file prefetches its ancestor
  directories, and hovering or focusing a folder row prefetches it on demand. Cold uncached loads
  suppress spinner flashes and show calm static `Loading…` text only after 250 ms.
- **Unified address and info bar.** Shown in both side-panel and maximized modes beneath the tab
  bar.
  - **Its root.** The root is the workspace the file or directory lies in (`Workspace`), otherwise
    the home directory (`~`), otherwise the machine's root (`/`). The host reports `FileRoot` with
    each file and directory listing, and both the path bar and the right-side file tree mount at
    that root dynamically (stripping `root.path` for `~` so `/home/user/project/docs` renders as
    `~ / project / docs`). When a deep file or directory is opened, the tree auto-expands its
    ancestor directories and highlights the selected entry without overriding later manual
    collapses.
  - **Folder links and directory view.** Markdown links targeting directories (with a trailing
    slash such as `./reports/`, `../docs/`, `~/project/`, `/tmp/out/`, or `file:///path/to/dir/`,
    or without a trailing slash when the host returns `file_is_directory`) open directly inside the
    Workbench as a closable directory tab (`kind: "dir"` in `history.state.meivaWorkspaceFile`)
    showing folders before files with parent navigation (`..`), file sizes, modified times, empty
    and truncated states, and Tier 1 `InlineError` + `Retry` only on cold failure. Directory tabs
    hide the file-only Download button in the path bar while keeping Refresh and the file-tree
    toggle.
  - **In-place folder drop-downs.** The path reads as one, `/` between its parts (no arrows). Clicking a part drops down that folder's entries, so the file's own folder
    lists its neighbours. Clicking a folder inside the drop-down expands or collapses it in place
    with per-level indentation while keeping its parent folder visible above (no `..` parent
    back-arrow row); clicking a file opens it as a tab and closes the drop-down. The bar reads from
    the machine of the file on show, and a file opened from it keeps that machine, even above
    another agent's workspace.
  - **Editing, middle truncation, and refresh.** Clicking the bar's empty end turns it into a text
    field holding the path, selected. Enter opens what was typed: a folder opens its drop-down, a
    file opens as a tab. Escape gives up. The bar keeps one height either way, and its rule is the
    panel's inset divider. On deep paths (more than two ancestor directories), the middle
    directories collapse behind an interactive `…` menu while keeping the leading folder, parent
    folder, and complete trailing filename readable (full path in the `title` tooltip). The right
    side of the bar carries container-responsive size/update metadata, a monochrome download icon
    button for any open workspace file (replacing the bottom download text link), a monochrome
    `Refresh` icon button (revalidating directory listings and the active file content/blob or
    document in place without blanking existing content), and the file-tree toggle.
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
- **File bytes.** Images, video, audio, PDF and downloads point the browser at
  `/api/agents/{agent}/files/media`, on this Host or the Agent's Host. The answer is streamed
  with `Range` support, so a video plays and seeks while it arrives, and there is no size limit.
  A transfer between Hosts has no total deadline; it fails when no byte arrives for 30 s. The
  session cookie admits these requests, from the same origin only.
Normal Markdown links are directly clickable in conversation messages and `to_user.md`;
explicit `.meiva/workspaces/<id>/...` references keep the viewer attached to the
active conversation's panel while routing content/raw reads and nested relative
Markdown links or images to `<id>`'s workspace across machines.

One shallow scanner per ops process polls numeric workspace roots and their
immediate `to_user.md` target, on a worker thread. Creation,
atomic replacement and deletion broadcast the `to_user_changed` event.
The global fold invalidates the affected agent's
document query and refreshes it on reconnect or when a
runner announces a workspace panel resync after startup. Refresh and
focus recheck the shared document's referenced file stamps so same-name
attachment replacements receive new versioned URLs even without a body edit.

Agent workspaces seed an empty `to_user.md` at boot, so the panel surface exists
from the agent's first turn; until the agent writes, the document area shows its
empty state, never nothing. Legacy `to_user.html` files are no longer read. Agent workspace guidance tells
agents to rewrite their current shared context into Markdown. Removed stored
format pins are ignored by the existing config-pin resolver.

A failed background refresh keeps the previous document visible silently
(Tier 0 in [Error states](../../frontend-components/error-states.md)). A failed
initial read shows `InlineError` in the document area (with `Retry` when
retryable). Files must remain
available on their source machine.
This is not an offline document store or an archival snapshot.

On desktop the home page mounts the Workbench for every selected agent (the document
area owns its empty state); on narrow viewports the header's toggle
opens the same Workbench as the reading view.
