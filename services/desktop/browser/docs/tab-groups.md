# Per-agent tab groups

Every page an agent creates is filed into the tab group titled `Meiva #<id>`
(`tab_groups/grouping.py`, extension worker `extension/group-*.js`). The title
is the whole identity: nothing maps an agent to a group id, so a daemon restart
or a Chrome restart needs no repair. The same fact is what lets the page TTL
survive those restarts: the title is the persistent proof that a page is the
stack's and whose it is (see "Page TTL across restarts" below).

## The invariant

**An agent's pages sit in at most one open group across the entire browser.**
Multiple Chrome windows in the shared browser are accidental edge cases rather
than separate workspaces, so `Meiva #<id>` titles converge globally across all
windows. Every entry point **converges** instead of assuming, reading Chrome's
own state:

1. list every open group for that agent across all windows, matching both the
   title `Meiva #<id>` and the earlier short title `M #<id>`;
2. keep one: the group with the most tabs, ties going to the lowest group id
   (a function of Chrome's state alone, so the choice is deterministic and a
   second pass has nothing left to do);
3. move every other group's tabs into it (`chrome.tabs.group`) and keep the
   keeper anchored in its window (`chrome.tabGroups.move`, since cross-window
   `chrome.tabs.group` can otherwise pull the group into the moved tab's window
   — measured on Chrome 156). Chrome deletes a group when its last tab leaves
   it, so the emptied duplicates disappear with the move;
4. rename the keeper to `Meiva #<id>` in place if it still has the short title;
5. report what it found and did (the group ids, the keeper, its window, how many
   were merged, how many tabs moved), which the daemon logs as a WARNING.

Groups with user titles stay scoped per window during session restore. New
agent groups and restored agent layouts use the full title `Meiva #<id>`. Closed
groups saved by Chrome stay outside the extension API and can be renamed
by convergence once reopened and visible to the worker.

When adding a tab, the worker resolves the CDP target with
`chrome.debugger.getTargets` without attaching a debugger. It converges again
after creating and titling a group to catch another creator that searched
during the brief interval when the new group had no title.

### Triggers

| Trigger | Where |
| --- | --- |
| every page creation | `meivaGroup(targetId, title)` converges that title across the browser before filing (`AgentTabGroups.group_new_page`) |
| session layout restore | `meivaApplyLayout(spec)` converges `Meiva #<digits>` (and short `M #<digits>`) groups through `meivaConvergeTitle` (`session_restore.reapply`) |
| daemon start and every upstream reconnect | `AgentTabGroups.converge_all()` -> `meivaConvergeAll()` (`mcp_daemon._serve_generation`) |
| page ledger reconciliation (first sweep, every sweep, every release) | read-only `meivaGroupedTargets()` -> `AgentTabGroups.tab_state()` |
| Chrome start and extension update/install | `chrome.runtime.onStartup` / `onInstalled` call `meivaConvergeAll()` inside the worker |

All four run the same stateless pass, and inside `browser-mcp` one shared
`ExtensionWorker` lock serializes `session_restore.reapply`, `converge_all`,
`group_new_page` and the pre-close ungroup (`release_target`, `close_target`) so
two callers never reload the extension underneath each other.

## Why a closed group is not a deleted group

Chrome keeps a group whose last tab closes as a **saved** group on the bookmarks
bar (measured on Chrome 155: the chip reads `Meiva #<id> group - Closed`). Saved
groups are outside the extension API: `chrome.tabGroups.query` returns only open
groups, `query({saved: true})` is rejected, the namespace exposes no delete, and
a saved group is neither a bookmark (`chrome.bookmarks.getTree()` does not list
it) nor a restore-able session (`chrome.sessions.getRecentlyClosed()` does not
either) -- measured on Chrome 153. So the title lookup above cannot see one, and
the next page for that agent would create a second group -- one more closed chip
per open/close cycle, and saved groups sync into the signed-in user's own Chrome.

## The rule

The daemon ungroups an agent group's **last** tab *before* closing it. Both
close paths take the page's **CDP target id** -- what Chrome itself knows, stable
for the life of the Chrome process -- and nothing this process remembers:

- `close_page` sent by an agent: `ChromeMcpDaemon._call` resolves the page id to
  its target (`page_lifecycle.target_of_page`) and calls
  `AgentTabGroups.release_target` before forwarding the close. A page this
  process created or already matched is known; any other one -- every page
  opened before a `browser-mcp` restart, since chrome-devtools-mcp numbers its
  pages afresh -- is matched by URL between a fresh `list_pages` and Chrome's
  `/json/list`, and only a URL that singles the page out on both sides counts.
  An ambiguous or vanished page is closed anyway with a WARNING (its group, if
  it was the last tab, stays saved).
- the page release and the TTL sweep: `AgentTabGroups.close_target`, the
  by-target-id close.

The decision about which tab may be ungrouped lives in the extension and reads
Chrome's state at that moment (`meivaUngroupLast(targetId)`): the tab must sit
in an agent's group (a `Meiva #<id>` or short `M #<id>` title, whichever
agent -- the tab is being closed either way) and that group must have no other
member, so a group the user made is never touched and a group with other tabs
stays. Neither caller passes a "this page is grouped" flag: a page's background
grouping can land after any earlier read, so the extension is always asked.

A page closed right after it was created may still have its background
`meivaGroup` in flight. Both paths first **wait** for that filing (never cancel
it: cancelling stops only this side's wait while the worker keeps grouping,
which could land after the ungroup), bounded by `GROUP_TIMEOUT_S`, and only then
spend the ungroup budget. Because Chrome stops an MV3 service worker ~30s after
idle while leaving open tab groups in the tab strip, the ungroup wakes/reloads
the worker via `ExtensionWorker` (`Extensions.loadUnpacked`) when needed. An
ungrouped last tab deletes its group instead of saving it (measured), so an
agent run of any duration leaves zero closed chips.

`release_target` is best-effort and warns only: a page that must close still
closes, and a failure to ungroup leaves a chip rather than blocking the close.
`close_target` raises instead (see "Page TTL across restarts").

## New groups are not pinned to the bookmarks bar

Chrome 158 saves every tab group, open or closed, and with its
`auto_pin_new_tab_groups` setting on (the default) pins each new one to the
bookmarks bar, from where the signed-in account syncs it into the user's own
Chrome. On every upstream connection the daemon turns that setting off
(`tab_groups/auto_pin.py`, `stop_pinning_new_tab_groups`): Chrome exposes it only
to its own settings page, so the daemon opens `chrome://settings/appearance` in
a **background** tab (`Target.createTarget` with `background: true`; measured on
Chrome 158: the tab stays `hidden` and never takes focus), reads the setting
through `chrome.settingsPrivate`, writes `false` only when it is on, reads it
back, and closes the tab -- in a `finally`, so a failure or timeout still closes
it. The settings page can be attachable before its document has defined
`chrome.settingsPrivate`, so the pass polls for that API first. The whole pass is
bounded by `AUTO_PIN_TIMEOUT_S` (10 s; a local Chrome does it in well under a
second), and a failure is one WARNING. This covers what the
ungroup cannot reach -- a tab closed by the page itself (`window.close()`), by a
script on the DevTools port or by the user -- and the open agent groups, which
were pinned too. Groups already pinned stay pinned; Chrome's UI removes them.

## Page TTL across restarts

A page's deadline and owner are kept in `<home>/run/browser-pages.json`, one
record per CDP target id (stable while the Chrome process lives; the daemon's page
ids are not): owner, wall-clock deadline, whether Chrome has shown the page in its
owner's group (`grouped`) and the URL last seen. The record is written when the
stack **creates** the page, an isolated-context page included, and it is the one
basis for closing it. The tab group only answers "did the user take it?": a record
is `grouped` once Chrome shows the page in `Meiva #<owner>` (the background grouping
reports it, or the next reconciliation sees it), and a `grouped` page that is no
longer in that group is the user's now -- its record is dropped and it is never
closed. An ungrouped record whose page shows up in **any** group that is not its
owner's (the user's own `Work` group, another agent's) is taken the same way; in its
owner's group it becomes `grouped`. A record that never became `grouped` (an isolated context, a grouping that
failed) is closed at its deadline. Every sweep and release first reconciles the file
with Chrome's tabs (`AgentTabGroups.tab_state()`: `/json/list` plus
`meivaGroupedTargets()`, group titles parsed by `agent_id_of_title`, which accepts
an exact `Meiva #<id>` or short `M #<id>` title). The last-tab cleanup
also recognizes either spelling for the same owner.

**A page in an agent group with no record is not adopted and not closed.** The
worker's `meivaApplyLayout` files tabs by URL when it restores a layout, so a user's
tab with the same URL as an agent page can end up in an agent group; closing it on
that evidence would close the user's tab. The number of such pages is logged on every
reconciliation. Two situations with evidence are handled:

1. **Chrome restart inheritance.** Only when Chrome restarted, meaning not one record
   of the ledger matches a page Chrome has: a record whose target is gone passes
   (original deadline, owner) to the one new page in the same owner's group with the
   same URL, when exactly one record and one page match and no other page in Chrome has
   that URL. A tab the user closed and restored while the rest are still there is not a
   restart: its record is just dropped. With several candidates, or a same-URL tab outside the
   group, nothing is passed: a leaked page is better than a closed user tab.
2. **One-time migration.** Decided when the daemon starts: if the ledger file does not
   exist (the first run of this mechanism), its first reconciliation adopts the pages
   in agent groups at that moment once with a fresh default TTL, each logged with owner
   and origin. Any saved ledger file counts as the decision made, whoever wrote it
   first (a page created before the first reconciliation saves one), so it never runs
   twice. A file that exists but cannot be read migrates nothing. Deleting the ledger
   file asks for the migration again; that is accepted. An adopted record is the
   weakest evidence the ledger holds, so `release_agent_page` leaves it alone and only
   the sweep closes it at its deadline.

Before every close the page is re-checked on a fresh read of Chrome: still there, not
taken by the user (above), and not the browser's last page. If that read fails the
whole pass ends (one warning; no per-page timeouts under the serial lock) and the run of
consecutive "due" sweeps is broken. The
last-tab ungroup (`meivaUngroupLast`) must succeed first (a failure aborts the close),
and a close counts only when the target is really gone; otherwise the record stays,
with the original deadline, and the next pass tries again (repeated failures of one
target are logged on the first and then every sixth time). A sweep closes a page only
when two consecutive sweeps found it due, and the first sweep after a daemon start
closes nothing, so a transient wall-clock step cannot close a page.

`AgentTabGroups.close_target` closes by target id through `/json/close/<id>` rather
than the upstream's `close_page`: chrome-devtools-mcp's page ids restart with its
process, its output carries no target ids, and it refuses to close its last page.
`renew_page` after a restart matches the agent's selected page to its own recorded
pages by URL and refuses an ambiguous match.
The agent's selected page itself is saved by target id (`browser-selected-pages.json`)
and restored on its first call after a restart; restoring it adds nothing to the ledger
and grants no right to close it, so a user tab the agent merely selected stays out of
every close path (see [operations](operations.md)).

**Interaction with the layout restore.** `meivaApplyLayout` matches tabs by URL
in strip order. Its one hazard for this mechanism is the same-URL user tab above;
the rules above make it a leaked page at worst, never a closed user tab, except one
residual case: the one-time migration adopts whatever sat in an agent group at that
moment, including a user's tab a past layout restore filed there by mistake.

Accepted leaks (the safe direction): if the extension returns an incomplete list once, a
`grouped` page missing from it is judged taken and loses its record; and a page that
does not close on `/json/close` (a beforeunload prompt) is, once ungrouped, judged taken
on the next pass. Both leave the page open.

## What this cannot fix

A tab closed outside this stack -- by the **user**, by the page itself
(`window.close()`), or by a script talking to the DevTools port directly --
never passes through `close_page`, so Chrome saves that group and nothing in
this stack can remove it (with auto-pinning off it is no longer pinned to the
bookmarks bar). Those saved groups are deleted from the Chrome UI. Reopening one
is Chrome's own action (`Open group`); this code never opens or deletes a saved
group.

## Single staged extension and toolbar pin state

`meiva-browser` keeps Chrome alive across `--keep-browser` restarts and release
rollouts. Loading directly from each release checkout's `extension/` directory
accumulated one `Meiva Tab Groups` entry per checkout path, each with a new
path-derived extension id. On Chrome 156, even without an `"action"` key in
`manifest.json`, Chrome synthesizes a fallback `M` toolbar item with
`extensionsPinnedByDefault: true`, so every new extension id appeared as another
pinned `M` icon and discarded any prior unpin toggle.

To keep one permanent extension identity:

1. `manifest.json` carries a fixed RSA public `"key"`, giving the extension one
   deterministic id regardless of checkout path;
2. `ExtensionWorker` stages `manifest.json` and `group-<hash>.js` atomically
   into `<home>/run/tab-groups-extension` (pruning older `group-*.js` files) and
   loads only that path;
3. before reusing or loading, `_worker_session` checks `Extensions.getExtensions`
   and calls `Extensions.uninstall` on any `"Meiva Tab Groups"` entry loaded from
   any other path, leaving user unpacked extensions untouched.
