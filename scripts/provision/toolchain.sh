#!/usr/bin/env bash
# uv — the package manager every Meiva unit and the verification image use.
# Accepts any working `uv` already on PATH (verified by exit 0 and non-empty
# `uv --version` output), and otherwise installs the latest `uv` via Astral's
# official installer.
#
# This installs ONLY the uv binary. Interpreter provisioning + dependency sync
# differ per consumer and stay with them: source development uses its locked
# dependency installer; the verification image builds its venv at run time from the
# commit under test's lockfile.
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_lib.sh"

install_uv() {
  prov_log "installing latest uv via astral.sh installer"
  curl -LsSf --retry 5 --retry-all-errors https://astral.sh/uv/install.sh | sh \
    || prov_die "failed to install uv from https://astral.sh/uv/install.sh"
  prov_log "uv installed"
}

# "Already present" has to mean WORKS, not exists. A 0-byte file with the exec
# bit set is run by the shell as an empty script — no output, exit 0 — so
# `command -v uv` finds it, the install is skipped, and every later `uv run
# <anything>` silently succeeds without doing the thing. That is exactly how the
# CI runner snapshot shipped a do-nothing uv and 36 hours of green CI ran zero
# tests. Version output is the discriminator: an empty file can fake an exit
# code, it cannot fake stdout.
if uv_out="$(uv --version 2>/dev/null)" && [ -n "${uv_out}" ]; then
  prov_log "uv already present (${uv_out})"
else
  install_uv
fi
