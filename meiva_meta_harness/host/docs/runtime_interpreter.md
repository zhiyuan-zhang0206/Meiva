# Loaded-runtime interpreter binding

`runtime_interpreter.py` names the interpreter and environment of the checkout
that loaded the running code: its `.venv`, its feature discovery root, and the
Git-visible source digest of its files. An explicitly targeted checkout stays
separate (`runtime_venv(checkout=...)`). Nothing here installs packages or grants
admission.

The consumers include service Python commands, process-agent interpreters,
platform console-script paths, and shell/session activation. Their lifecycle,
enabled-state, credentials, and supervision owners do not change.

## Loaded code and local birth evidence

The settings-free verifier records an explicit source identity: the canonical
loaded module directory, native interpreter, virtual-environment prefix, expected
cwd, and Git-visible source digest (dirty and untracked nonignored bytes included).
It does not seal ignored build outputs or editable dependencies. Only
`kind="source"` identities are produced.

`base.native_process.loaded_commit` separately captures the code image at process
entry: a checkout's Git commit, or a release tree's `.meiva-release.json` record.
The Agent Host reports that image's commit in `/healthz`; the deployer checks it
against the release commit it activated. Full loaded-runtime verification
belongs at process admission, not heartbeat or inbox-claim frequency.

This is local evidence, not a fleet barrier, resource-predecessor closure or a
protocol-version grant. Hosted admission is its own single UPDATE of the agent row.
