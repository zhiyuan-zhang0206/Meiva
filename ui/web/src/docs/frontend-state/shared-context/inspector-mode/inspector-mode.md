# Inspector mode in the right sidebar

The right sidebar has its own open state. Desktop remembers that choice in the
browser, and narrow layouts start with the full-screen reading view closed.
The conversation header, a file link or file history entry, and a left-sidebar
activity shortcut each open the right sidebar. Its collapse control or the
mobile Back to messages button closes it. A stored Inspector preference can
change the body of an open sidebar.

The magnifier switches the sidebar body between Inspector and the selected
tab. It keeps the active file or document in place, including the address and
each agent's own document scroll position across magnifier and shortcut entry.
On mobile, following a Descendants link returns to the selected conversation.
Closing a file tab selects its
neighbor or Shared context. The sidebar stays open.

Opening a file or restoring a file from browser history selects the file view.
Opening the same file again performs the same action when Inspector is showing.
The history entry retains the conversation that was presented when the file
opened. An activity shortcut closes what covers the conversation and opens the
composer dock on the matching tab.

The reading area, title bar and separate question queue are described in
[shared user context](../shared-context.md). The file address is documented in
[panel navigation history](../../navigation-history.md).

The live conversation's open choice is tab-local and scoped to the selected
agent: it rides the tab's session storage, so another tab keeps its own.
