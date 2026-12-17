#!/bin/bash
# Emit, as JSON on stdout, the versions of the agent CLIs actually installed in
# this image. Baked into /opt/pawflow/cli_versions.json at build time and read
# back by core/update_manager.py, so the server reports what is really in the
# image instead of re-deriving it from build args.
#
# Antigravity is installed from an unversioned install script: whatever its
# binary reports here is the only version signal that exists for it. A CLI that
# fails to report gets an empty string, which the server renders as unknown.

set -u

version_of() {
  local out
  out="$("$1" --version 2>/dev/null | head -n 5)" || true
  printf '%s' "$out" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[^[:space:]]*' | head -n1
}

# Pi has printed its version on stderr (0.x) and on stdout (1.x): read both.
version_of_any_stream() {
  local out
  out="$("$1" --version 2>&1 | head -n 5)" || true
  printf '%s' "$out" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[^[:space:]]*' | head -n1
}

printf '{\n'
printf '  "claude": "%s",\n' "$(version_of claude)"
printf '  "codex": "%s",\n' "$(version_of codex)"
printf '  "gemini": "%s",\n' "$(version_of gemini)"
printf '  "cursor": "%s",\n' "$(version_of cursor-agent)"
printf '  "grok": "%s",\n' "$(version_of grok)"
printf '  "opencode": "%s",\n' "$(version_of opencode)"
printf '  "pi": "%s",\n' "$(version_of_any_stream pi)"
printf '  "jcode": "%s",\n' "$(version_of jcode)"
printf '  "hermes": "%s",\n' "$(version_of hermes)"
printf '  "antigravity": "%s",\n' "$(version_of agy)"
# The ACP server is pinned by build arg; its VERSION file is the record.
printf '  "antigravity_acp": "%s"\n' "$(cat /opt/pawflow/antigravity-acp/VERSION 2>/dev/null | head -n1)"
printf '}\n'
