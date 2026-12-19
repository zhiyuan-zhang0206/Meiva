# Lifecycle caller attribution

The root supervisor and the legacy cluster lifecycle commands that used this
caller block were retired with the supervision layer in December 2026. The wire
shape and the redaction helpers remain in `base/native_process/root_control/`
because the protocol parser and tests still validate them; no current server
persists or audits this block.

## On the wire

A state-changing request (`up`, `down`, `force-down`, `restart`, `shutdown`)
carries an optional `caller` object; `parse_request` validates its shape
fail-fast and rejects it on every other verb:

    {"verb": "down", "name": "host", "caller": {
        "pid": 4821, "ppid": 4800, "uid": 501,
        "cwd": "/Users/x/Meiva",
        "argv": ["meiva", "stop", "-y"],
        "agent_id": "1818", "machine": "macmini",
        "operation_id": "stop@1792322999",
        "env_keys": ["DEEPSEEK_API_KEY"]}}

`caller_identity(environ, pid=...)` in
`base/native_process/root_control/client.py` builds the block. The `pid`, `ppid`
and `uid` are read at that boundary; `argv` is truncated (32 items, 200
characters each) and redacted — a sensitive flag (`--token`, `--password`, `-p`,
…) loses its value, whether separate or `--flag=value`; and `env_keys` carries
only the names of credential-shaped variables, never their values. `machine` is
the kernel hostname, and `operation_id` is the launcher's `MEIVA_OPERATION_ID`
when present.

## Retired root and audit

Previously the retired root supervisor persisted the block in each unit's intent
record, and the legacy lifecycle commands recorded
`lifecycle_request` and `lifecycle_result` audit events. Both the root supervisor
and those commands were retired with the supervision layer; the child
`caller` payload remains evidence, not authentication, wherever a caller still
constructs it.

Parent: [Root control contract — protocol and Unix-socket client](root_control.md).
