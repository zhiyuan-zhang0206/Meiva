# syntax=docker/dockerfile:1.7
# Pre-baked Linux (ubuntu:24.04, linux/amd64) CI runner image for Meiva.
#
# Eliminates per-job apt-get and binary bootstrap overhead for heavy backend
# and Playwright E2E shards by pre-installing:
#   - Pinned uv + CPython (from .python-version) in /opt/uv-python
#   - Node.js 22 LTS + npm + Corepack + pnpm (COREPACK_HOME=/opt/corepack)
#   - Playwright Chromium Ubuntu 24.04 system shared libraries and fonts
#   - Non-root `runner` user (UID 1001 / GID 1001) matching GitHub-hosted
#     ubuntu-24.04 runners so mounted workspaces need no chown.

ARG UV_VERSION="0.13.1"
ARG PNPM_VERSION="11.9.0"

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv_bin

FROM ubuntu:24.04

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG UV_VERSION
ARG PNPM_VERSION

LABEL org.opencontainers.image.source="https://github.com/zhiyuan-zhang0206/Meiva" \
      org.opencontainers.image.description="Pre-baked Ubuntu 24.04 CI runner image for Meiva data-plane and Playwright E2E jobs"

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Etc/UTC \
    LANG=en_US.UTF-8 \
    LC_ALL=en_US.UTF-8 \
    PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
    UV_PYTHON_INSTALL_DIR="/opt/uv-python" \
    COREPACK_ENABLE_DOWNLOAD_PROMPT="0" \
    COREPACK_HOME="/opt/corepack"

# Layer 1: Base CLI, build essentials, locales, and Playwright Chromium Ubuntu
# 24.04 (noble) OS shared libraries + fonts (exact closure from playwright's
# ubuntu24.04-x64 `tools` + `chromium` native dependency manifest).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        bzip2 \
        ca-certificates \
        curl \
        file \
        fonts-freefont-ttf \
        fonts-ipafont-gothic \
        fonts-liberation \
        fonts-noto-color-emoji \
        fonts-tlwg-loma-otf \
        fonts-unifont \
        fonts-wqy-zenhei \
        git \
        gnupg \
        iproute2 \
        jq \
        libasound2t64 \
        libatk-bridge2.0-0t64 \
        libatk1.0-0t64 \
        libatspi2.0-0t64 \
        libcairo2 \
        libcups2t64 \
        libdbus-1-3 \
        libdrm2 \
        libfontconfig1 \
        libfreetype6 \
        libgbm1 \
        libglib2.0-0t64 \
        libnspr4 \
        libnss3 \
        libpango-1.0-0 \
        libpq-dev \
        libx11-6 \
        libxcb1 \
        libxcomposite1 \
        libxdamage1 \
        libxext6 \
        libxfixes3 \
        libxkbcommon0 \
        libxrandr2 \
        locales \
        lsb-release \
        lsof \
        openssh-client \
        pkg-config \
        procps \
        psmisc \
        python3 \
        python3-dev \
        python3-venv \
        ripgrep \
        sudo \
        tzdata \
        unzip \
        xfonts-cyrillic \
        xfonts-scalable \
        xvfb \
        xz-utils \
        zstd \
    && locale-gen en_US.UTF-8 \
    && update-locale LANG=en_US.UTF-8 \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb /var/cache/apt/*.bin

# Layer 2: Node.js 22 LTS (+ npm, Corepack, and pre-warmed pnpm).

RUN set -euo pipefail \
    && install -d -m 0755 /usr/share/keyrings \
    && curl -fsSL --retry 5 --retry-all-errors https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
        | gpg --batch --yes --dearmor -o /usr/share/keyrings/nodesource.gpg \
    && codename="$(lsb_release -cs)" \
    && printf '%s\n' \
        "deb [signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
        > /etc/apt/sources.list.d/meiva-ci.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        nodejs \
    && node --version | grep -Eq '^v22\.' \
    && npm install -g --force corepack@latest \
    && mkdir -p /opt/corepack \
    && corepack enable --install-directory /usr/local/bin \
    && corepack prepare "pnpm@${PNPM_VERSION}" --activate \
    && test "$(pnpm --version)" = "${PNPM_VERSION}" \
    && npm cache clean --force \
    && rm -rf /root/.npm /root/.cache /var/lib/apt/lists/* /var/cache/apt/archives/*.deb /var/cache/apt/*.bin

# Layer 3: Pinned uv + CPython interpreter from .python-version.
COPY --from=uv_bin /uv /uvx /usr/local/bin/
COPY .python-version /tmp/.python-version

RUN set -euo pipefail \
    && test "$(uv --version | awk '{print $2}')" = "${UV_VERSION}" \
    && py_ver="$(tr -d '[:space:]' < /tmp/.python-version)" \
    && mkdir -p /opt/uv-python \
    && UV_PYTHON_BIN_DIR=/usr/local/bin uv python install "${py_ver}" --default \
    && python3 --version | grep -Fq "${py_ver}" \
    && rm -f /tmp/.python-version \
    && rm -rf /root/.cache

# Layer 4: Non-root `runner` user (UID 1001 / GID 1001) matching GitHub-hosted
# ubuntu-24.04 runners, with passwordless sudo and shared runtime ownership.
RUN groupadd --gid 1001 runner \
    && useradd --uid 1001 --gid 1001 --create-home --shell /bin/bash runner \
    && echo "runner ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/runner \
    && chmod 0440 /etc/sudoers.d/runner \
    && chown -R runner:runner /opt/uv-python /opt/corepack /home/runner \
    && chmod -R a+rX /opt/uv-python /opt/corepack \
    && chmod 1777 /tmp /var/tmp

USER runner
WORKDIR /home/runner
