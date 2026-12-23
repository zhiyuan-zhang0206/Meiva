# Interpreter binding

`runtime_interpreter.py` names the environment of the checkout that loaded the running code: its
`.venv`. An explicitly targeted checkout stays separate (`runtime_venv(checkout=...)`). Nothing
here installs packages or grants admission.

The consumers include service Python commands, process-agent interpreters, platform console-script
paths, and shell/session activation. Their lifecycle, enabled-state, credentials, and supervision
owners do not change.

## Loaded code

`base.native_process.loaded_commit` captures the code image at process entry: a checkout's Git
commit, or a release tree's `.meiva-release.json` record. The Agent Host reports that image's commit
in `/healthz`; the deployer checks it against the release commit it activated.
