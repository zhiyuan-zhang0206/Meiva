# Legacy Owner Workblock durations

The release could time newly executed turns, but settled turns from before the
timing table still showed a durationless Workblock. These older turns can use
their sealed provider records and local reply publication to recover timing at
read time. This avoids rewriting historical databases. A queued message's
receipt is useful for the conversation timestamp, while the exact native input
timestamp marks when the harness began processing it.

The browser can also recover a settled Workblock span from timestamped work
items when the server entry has incomplete timing. The visible duration uses
the same one-second minimum when the block is active and after it settles.
