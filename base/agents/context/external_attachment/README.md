# External attachment kernel

An external process acting as a Meiva agent binds one borrowed identity into its
own Python process. The identity in use today is a **harness registration** (a
provider runtime acting as an agent), implemented by
`meiva/self/harness/attachment.py` (see
[Harness attach](../../../../meiva/self/harness/docs/harness-attach.md) for the
handle and what it proves).

This package owns the identity-independent half:

| Step | What it does | Why it matters |
|---|---|---|
| refuse | a host runtime, an already-attached process and an exec turn are refused | one process, one borrowed identity |
| boot | config, machine, database and client set | an independent attachment owns its clients; a nested one reuses the bound context |
| admit | every SDK call passes one gate that revalidates the identity | an expired registration stops the process at its next action |
| close | close admission, seal, deliver telemetry, detach, restore the prior context | a later cleanup error never replaces the first failure; an attachment that reused a bound context's clients owns no producer and delivers nothing |

A subclass supplies `_prepare` and `_validate` (how its identity is proved) and
the context hooks the sequence calls.

## Failure behaviour

A refusal or an expired identity raises at the call site; the kernel never
degrades to "an attachment that writes anyway". `close()` runs the same cleanups
in the same order, and preserves the first exception while attaching later ones
as notes.
