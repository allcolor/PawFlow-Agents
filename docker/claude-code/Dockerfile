FROM node:22-slim

# CVE-2026-109518: never let APT retry a download, and upgrade APT first.
RUN echo 'Acquire::Retries "0";' > /etc/apt/apt.conf.d/00pawflow-no-retries \
    && apt-get update && apt-get install -y --no-install-recommends --only-upgrade apt \
    && rm -rf /var/lib/apt/lists/*

# System deps for Claude Code/Codex/Gemini + Python for MCP bridge + display for auth login.
# ripgrep + GNU time are baseline tools every PawFlow image ships (agent CLIs
# and the MCP bridge shell out to `rg`; benchmarks use `/usr/bin/time`).
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip git ca-certificates curl unzip chrony tmux bubblewrap tini ripgrep time \
    xvfb x11vnc novnc websockify chromium dbus-x11 xterm \
    fuse3 python3-pyfuse3 python3-trio \
    && rm -rf /var/lib/apt/lists/*
# fuse3/pyfuse3/trio: a container started on a relay host mounts its session
# view itself (pawflow_relay.runtime_fs_mount, docs/RELAY_CLI_EXECUTION_PLAN.md).

# Use upstream rclone instead of the distro package so OAuth config generation
# and relay-side mount behavior match current rclone releases.
ARG DOWNLOAD_RCLONE_VERSION=current
RUN curl -fsSL "https://downloads.rclone.org/rclone-${DOWNLOAD_RCLONE_VERSION}-linux-amd64.zip" -o /tmp/rclone.zip \
    && unzip -q /tmp/rclone.zip -d /tmp/rclone-dist \
    && install -m 0755 /tmp/rclone-dist/*/rclone /usr/local/bin/rclone \
    && rclone version \
    && rm -rf /tmp/rclone.zip /tmp/rclone-dist

# Install agent CLIs (Claude Code + Codex + Gemini + Antigravity) — single image hosts them;
# the pool decides which binary to exec per-spawn so they share base layers + caches.
#
# CLI versions are injected as build args by build.sh, which resolves the latest
# published npm version of each at build time. Pinning to the resolved version
# makes the version part of this layer's cache key: an unchanged version reuses
# the cached layer (no reinstall), while a new upstream release changes the arg
# and invalidates the layer so the rebuild installs the new CLI. Defaults to
# `latest` for direct `docker build` invocations that do not pass the args.
ARG CLAUDE_CODE_VERSION=latest
ARG CODEX_VERSION=latest
ARG GEMINI_VERSION=latest
ARG OPENCODE_VERSION=latest
ARG PI_VERSION=latest
RUN npm install -g \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
        "@openai/codex@${CODEX_VERSION}" \
        "@google/gemini-cli@${GEMINI_VERSION}" \
        "opencode-ai@${OPENCODE_VERSION}" \
        "@earendil-works/pi-coding-agent@${PI_VERSION}" \
    && curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin

# Hosted MCP clients (docs/HOSTED_MCP_AGENTS_PLAN.md) that are not on npm:
# JCode and Hermes ship official install scripts that write under $HOME. They
# run here with a HOME under /opt/pawflow, made world-readable, so the
# unprivileged run uid of a hosted container can execute them. Versions are
# resolved by build.sh (resolve_native_versions.cjs) and are part of the
# layer's cache key. Installer telemetry is disabled.
ARG JCODE_VERSION=
ARG HERMES_RELEASE=
RUN set -eu; \
    echo "jcode=${JCODE_VERSION:-latest} hermes=${HERMES_RELEASE:-stable}"; \
    mkdir -p /opt/pawflow/jcode-home /opt/pawflow/hermes-home; \
    curl -fsSL https://jcode.sh/install -o /tmp/jcode-install.sh; \
    HOME=/opt/pawflow/jcode-home JCODE_INSTALL_DIR=/usr/local/bin \
      JCODE_VERSION="${JCODE_VERSION}" JCODE_NO_TELEMETRY=1 DO_NOT_TRACK=1 \
      bash /tmp/jcode-install.sh; \
    curl -fsSL https://hermes-agent.nousresearch.com/install.sh -o /tmp/hermes-install.sh; \
    HOME=/opt/pawflow/hermes-home DO_NOT_TRACK=1 \
      bash /tmp/hermes-install.sh --channel stable \
        --dir /opt/pawflow/hermes-agent \
        --hermes-home /opt/pawflow/hermes-home/.hermes \
        --non-interactive --skip-browser --skip-computer-use \
        --no-gateway-service; \
    ln -sf /opt/pawflow/hermes-agent/.hermes/bin/hermes /usr/local/bin/hermes; \
    chmod -R a+rX /opt/pawflow/jcode-home /opt/pawflow/hermes-home /opt/pawflow/hermes-agent; \
    jcode --version; hermes --version; pi --version; \
    rm -f /tmp/jcode-install.sh /tmp/hermes-install.sh

# Native release bundles are installed outside any user's auth home. Preserve
# Cursor's complete bundle and use explicit names: both installers alias `agent`.
ARG CURSOR_VERSION=2026.09.02-c22c1a3
ARG GROK_BUILD_VERSION=1.0.13
RUN set -eu; \
    case "$(uname -m)" in \
      x86_64) cursor_arch=x64; grok_arch=x86_64 ;; \
      aarch64) cursor_arch=arm64; grok_arch=aarch64 ;; \
      *) exit 1 ;; \
    esac; \
    mkdir -p /opt/pawflow/cursor; \
    curl -fsSL "https://downloads.cursor.com/lab/${CURSOR_VERSION}/linux/${cursor_arch}/agent-cli-package.tar.gz" -o /tmp/cursor.tar.gz; \
    tar --strip-components=1 -xzf /tmp/cursor.tar.gz -C /opt/pawflow/cursor; \
    ln -s /opt/pawflow/cursor/cursor-agent /usr/local/bin/cursor-agent; \
    curl -fsSL "https://x.ai/cli/grok-${GROK_BUILD_VERSION}-linux-${grok_arch}" -o /usr/local/bin/grok; \
    chmod 0755 /usr/local/bin/grok; \
    cursor-agent --version; \
    grok --version; \
    rm /tmp/cursor.tar.gz

# Google's official Antigravity ACP server (ACP registry entry `antigravity-acp`).
# It is a self-contained ELF; core/antigravity_acp_pool.py execs
# /opt/pawflow/antigravity-acp/agy_acp_server.par --uid= inside this image.
# Pinned by version and archive digest: a new release is a deliberate change
# of both build args, never a silent download of "latest".
ARG ANTIGRAVITY_ACP_VERSION=1.1.1
ARG ANTIGRAVITY_ACP_SHA256=38f62d01b32deb0907b3d39a71ec301fd36369f6ffd1cf262d4af385177f79df
RUN set -eux; \
    curl -fsSL "https://dl.google.com/agy-extensions/releases/linux/agy-acp-server-agy_acp_server_${ANTIGRAVITY_ACP_VERSION}-linux-x86_64.zip" \
      -o /tmp/agy-acp.zip; \
    echo "${ANTIGRAVITY_ACP_SHA256}  /tmp/agy-acp.zip" | sha256sum -c -; \
    mkdir -p /opt/pawflow/antigravity-acp; \
    unzip -q /tmp/agy-acp.zip -d /opt/pawflow/antigravity-acp; \
    chmod 0755 /opt/pawflow/antigravity-acp/agy_acp_server.par /opt/pawflow/antigravity-acp/localharness_external; \
    printf '%s\n' "${ANTIGRAVITY_ACP_VERSION}" > /opt/pawflow/antigravity-acp/VERSION; \
    rm -f /tmp/agy-acp.zip

# Create non-root user (Claude Code refuses --dangerously-skip-permissions as root)
# node:22-slim has UID 1000 as 'node' — rename to 'pawflow' for consistency
RUN if id -u node 2>/dev/null; then usermod -l pawflow -d /home/pawflow -m node && groupmod -n pawflow node; \
    elif ! id -u pawflow 2>/dev/null; then groupadd -g 1000 pawflow && useradd -u 1000 -g 1000 -m -s /bin/bash pawflow; fi

# /cc_sessions is the host CLAUDE_SESSIONS_DIR mount (set up by the pool
# at `docker run`). The per-exec mount-namespace then binds the user's
# slot `/cc_sessions/<user>` over `/cc_sessions` so CC sees its conv
# tree at `/cc_sessions/<conv>/<agent>` — the same canonical path the
# user's relay exposes via server-fs FUSE. CLAUDE_CONFIG_DIR is set
# per-exec to that conv path; the value here is just a sane default for
# diagnostics outside an exec.
WORKDIR /home/pawflow

ENV HOME="/home/pawflow"
ENV CLAUDE_CONFIG_DIR="/home/pawflow"
ENV PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ENV USER="pawflow"

# No interactive prompts
ENV CI=true

# Auth login entrypoints (server-side OAuth login via noVNC + Chromium).
# One per CLI: claude / codex / gemini. Each spawns Xvfb + x11vnc +
# websockify and drives its CLI's interactive OAuth flow, then copies
# the resulting credentials file to /workspace for the host action to pick up.
COPY auth_login.sh /opt/pawflow/auth_login.sh
COPY codex_auth_login.sh /opt/pawflow/codex_auth_login.sh
COPY gemini_auth_login.sh /opt/pawflow/gemini_auth_login.sh
COPY agy_auth_login.sh /opt/pawflow/agy_auth_login.sh
COPY agy_acp_auth_login.sh /opt/pawflow/agy_acp_auth_login.sh
COPY agy_acp_login.py /opt/pawflow/agy_acp_login.py
COPY rclone_auth_login.sh /opt/pawflow/rclone_auth_login.sh
COPY native_cli_login.py /opt/pawflow/native_cli_login.py
RUN chmod +x /opt/pawflow/auth_login.sh /opt/pawflow/codex_auth_login.sh /opt/pawflow/gemini_auth_login.sh /opt/pawflow/agy_auth_login.sh /opt/pawflow/agy_acp_auth_login.sh /opt/pawflow/agy_acp_login.py /opt/pawflow/rclone_auth_login.sh

# Browser wrapper for Claude Code auth login (Chromium with Docker-safe flags)
RUN printf '#!/bin/bash\nexec chromium --no-sandbox --disable-gpu --disable-dev-shm-usage --disable-software-rasterizer --window-size=1280,800 "$@"\n' \
    > /usr/local/bin/open-browser && chmod +x /usr/local/bin/open-browser
RUN mkdir -p /usr/local/share/applications && \
    printf '[Desktop Entry]\nType=Application\nName=Chromium\nExec=/usr/local/bin/open-browser %%U\nMimeType=text/html;x-scheme-handler/http;x-scheme-handler/https;\n' \
    > /usr/local/share/applications/chromium.desktop

# Python deps for MCP bridge and observer proxies
RUN pip3 install --break-system-packages --no-cache-dir json-repair h2

# MCP bridge + PawFlow SDK are NOT baked — the CC pool spawn in
# core/claude_code_pool.py dev-mounts them onto /opt/pawflow/*.py from
# the host tree, so iterating on the bridge is rebuild-free. We just
# pre-create the directory so the binds have a target.
RUN mkdir -p /opt/pawflow /workspace /relay /cc_sessions \
    && chown pawflow:pawflow /opt/pawflow /workspace /relay /cc_sessions
ENV PYTHONPATH="/opt/pawflow"

# Record the versions of the CLIs actually installed above. core/update_manager.py
# reads this file back (docker run --rm --entrypoint cat) to report what is in the
# image. It is the only version signal Antigravity has, since its install script
# is unversioned — refreshing it requires a forced (--no-cache) rebuild.
COPY stamp_versions.sh /opt/pawflow/stamp_versions.sh
RUN chmod +x /opt/pawflow/stamp_versions.sh \
    && /opt/pawflow/stamp_versions.sh > /opt/pawflow/cli_versions.json \
    && cat /opt/pawflow/cli_versions.json \
    && chown -R pawflow:pawflow /home/pawflow
# The CLIs probed above (and by the earlier --version checks) run as root with HOME=/home/pawflow
# and leave root-owned ~/.config, ~/.cache, ~/.gemini behind. Chromium then
# cannot write its profile and aborts (crashpad "--database is required"),
# so `claude auth login` in the server login container never gets a browser.

USER pawflow
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["claude"]
