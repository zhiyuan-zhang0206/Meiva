# Restore active-turn Chat steering for the standalone Owner

The first standalone Owner executor held inbox admission until its provider
turn settled. A second committed message woke the same worker, which was
waiting for that settlement. Tool-heavy turns could leave new Chat input
waiting for the duration of the tool work.

The existing foreground owns steering. Its reader associates each additional
receipt with the provider turn that confirms it in context. Antigravity and
Codex check the active target at dispatch. Claude can revive a submitted
message as a successor turn and the same reader stays to observe its result.

The journal reserves a receipt before attempting delivery. A refusal releases
that reservation at its original inbox position. Provider context acknowledgements
make the corresponding input visible. An uncertain attempt survives the daemon
and requires provider evidence before another claim can proceed. Sealed inputs
share the provider turn evidence and the last input attributed to each answer
owns its publication.
