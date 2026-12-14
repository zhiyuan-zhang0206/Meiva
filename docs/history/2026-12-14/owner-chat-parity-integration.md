# Owner Chat parity integration

The reviewed Owner changes share the same conversation state. Pending messages
stay separate from the active work block while the Owner clock drives elapsed
time. Reconciliation settles a fenced turn, reports its activity, wakes the
inbox, and emits one timeline notification after the transaction commits.

Internal harness notes appear in the scoped operator working block. The legacy
unscoped timeline continues to expose published replies and excludes private
assistant text. Opening a file from Chat or a workspace document uses the
shared tab history and exits the Inspector, including when the Inspector was
opened from a subagent badge.
