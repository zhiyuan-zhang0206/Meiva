# Jump to the quoted passage

A message quote saves the selected Markdown and the source message ID. Matching
the rendered excerpt against the rendered source makes earlier quotes work
without new metadata and lets a jump span inline formatting and paragraphs.
When identical passages appear more than once, the first match in reading order
is used. The row remains reachable if its passage has been edited away.

The quote card advertises its destination and gives the reader a larger click
target. Expansion and removal keep their own controls so reading or removing a
quote leaves the reader in place.

## Visual follow-up

The quote card uses neutral grays in both themes. Warm color is reserved for the
temporary jump highlight. The highlight paints one rectangle per visual line
so inline code padding cannot interrupt the mark. It follows the message as the
reader scrolls and is remeasured when the row reflows.

Message quotes show a leading return arrow and file quotes show a trailing
arrow toward the Workbench. Both actions retain their accessible names and
hover hints while the card shows only the source and the icon.
