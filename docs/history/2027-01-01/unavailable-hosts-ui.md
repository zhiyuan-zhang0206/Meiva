# Keep Host availability out of conversation chrome

A sleeping Host used to take space above every conversation and add notices
to the Agent Sidebar's Status popover. On 2027-01-01 the user chose Settings
and New Agent as the places to look up unavailable Hosts. Conversation errors
continue to describe the selected Agent or a roster read that needs a retry.

Settings shows the roster snapshot from the moment it opens. The native
shell replaces the console with its bundled settings page, so the snapshot
travels with that navigation and can be discarded when the user leaves.
New Agent uses its creation options because machine availability matters there
as a choice the user can act on.
