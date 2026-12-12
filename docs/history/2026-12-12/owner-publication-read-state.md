# Fence publication read-state changes at the committing owner

The owner applies local and remote read-state commands through the same
signed request boundary. It checks current membership, the signed target,
action and body, and the exact active placement in the agent database before
reading an operation receipt. Moving or freezing an agent therefore changes
what callers can do even if a matching receipt already exists.

The command key stays stable across route changes. The owner measures the
delivered publication upper bound in the transaction that applies a new seen
cursor. The routing envelope can change without changing that committed
business result.
