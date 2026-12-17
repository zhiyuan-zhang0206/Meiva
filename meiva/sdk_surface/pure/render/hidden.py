# meiva:note
# Members hidden from `meiva.help()` by runtime posture rather than removed from the surface:
# external harnesses do not own the native loop (`attach`, `compact`).
HARNESS_HIDDEN_SELF_MEMBERS: frozenset[str] = frozenset(
    {
        "meiva.self.attach",
        "meiva.self.compact",
    }
)
