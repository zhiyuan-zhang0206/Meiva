#!/usr/bin/env bash
# The system layer of a Linux Meiva host: Python 3.12 + build tools, then the
# shared provision pieces — node 22 and CLI tools. Composes
# scripts/provision/* so the package logic lives in one place.
#
# Use it to bring a bare Debian/Ubuntu box up to "can run Meiva" in one call;
# `meiva init` and `meiva start` then set up the Host. Not required on a host that already
# has the toolchain.
#
# Idempotent, runs as root (or via sudo). macOS prod is provisioned via brew.
set -euo pipefail

if ! command -v apt-get >/dev/null 2>&1; then
  echo "install-system.sh: Debian/Ubuntu only (apt-get); macOS uses brew." >&2
  exit 2
fi
export DEBIAN_FRONTEND=noninteractive
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Python 3.12 + build tools and cron for OS job registration and retirement.
apt-get update
apt-get install -y --no-install-recommends \
  python3.12 python3.12-venv python3.12-dev python3-pip \
  build-essential ca-certificates cron curl gnupg locales

bash "${HERE}/node.sh"
bash "${HERE}/install-cli-tools.sh"
