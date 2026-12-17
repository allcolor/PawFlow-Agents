# Relay CLI Execution (first slice) — Implementation Plan

Status: **in progress** — steps 1-3 shipped (Docker routing and policy,
reverse tunnel, in-container session view); `claude-code-interactive`,
`cc_mcp`, `codex-interactive`, `codex_mcp`, `antigravity-interactive` and
`agy_mcp` start on a relay through
`cli_execution_relay`, and their webchat terminal is a relay host terminal
limited to `docker exec -it --user <uid:gid> pf-<name> tmux attach -t
pawflow` (`pawflow-agy` for Antigravity). Hosted MCP agents (`hosted_*`)
also run on a relay. Every Docker command reaches the relay through its
`cli_runtime` host action, which re-checks the policy itself (section 6).
The stream providers `claude-code` (`-p`), `codex-app-server` and `gemini`
start their pool container on the relay and reach their long-lived process
through a dial-back stream (section 7), as do `opencode` and the native ACP
agents (`cursor-acp`, `grok-build-acp`). Orphans of a previous server run are removed from the relay
when the next container starts there. Decision 2026-12-17 (Quentin): run the CLI provider
containers on a relay's host instead of the PawFlow server, starting with a
small slice compatible with the full design in
[REMOTE_CLI_COMPUTE_POOL_PLAN.md](REMOTE_CLI_COMPUTE_POOL_PLAN.md).

This slice is **one explicit execution relay per LLM service**. Pools,
scheduling, enrollment and the Relay Desktop compute panel stay in the full
plan.

## 1. Outcome

An `llmConnection` names a connected relay in `cli_execution_relay`. Every
container that service needs is then started by Docker **on that relay's
host**: same image, same session files, same tmux, same tools. When the relay
is absent, the call fails with an explicit error; it never silently falls
back to the server (full plan, invariant "no silent fallback").

Delivery order:

1. `claude-code-interactive` and `cc_mcp` (tmux + short `docker exec`).
2. `codex-interactive`, `codex_mcp`, `antigravity-interactive`, `agy_mcp`,
   hosted MCP agents (same mechanism).
3. `claude-code -p`, `codex-app-server`, `gemini`, ACP and OpenCode, which
   keep a stdin/stdout stream open for the whole turn (process streams over
   the relay).

## 2. Requirements on the relay host

- Any host whose Docker runs Linux containers: Linux, Windows (Docker
  Desktop, WSL 2 backend, or Docker Engine inside WSL) and macOS. Nothing
  in this design depends on the host's own filesystem or mount namespace:
  the session view is mounted inside each CLI container (section 5) and
  the container reaches PawFlow through `host.docker.internal`
  (section 7).
- Relay started with `--allow-local` (host helper) and a new
  `--allow-exec`; the server sends Docker argv to the host helper's
  `cli_runtime` action, which checks them again (section 6).
- The image `pawflow-claude-code:latest` present on the host. It is never
  published or redistributed (it embeds proprietary CLIs): it is built on
  the host, either with **PawFlow Relay Desktop → Build CLI Image** (the
  build context `docker/claude-code` ships in the desktop runtime; the CLI
  versions are resolved like `build.sh` does) or with
  `bash docker/claude-code/build.sh` from a checkout. A container start that
  fails because the image is missing says so and names both ways.

## 3. Configuration

| Field | Meaning |
|---|---|
| `cli_execution_relay` | Relay id or expression. Empty: Docker on the PawFlow server (current behavior). |

It is independent of `egress_relay` (where vendor traffic leaves). Both may
name the same relay.

## 4. Docker behind one interface

`core/cli_runtime/docker_backend.py`:

- `DockerBackend.run(args, *, timeout, input=None, env=None) ->
  CompletedProcess` for short Docker verbs (`run`, `exec`, `cp`, `inspect`,
  `rm`, `ps`, `image inspect`).
- `LocalDockerBackend`: today's `subprocess.run(docker_cmd() + args)`.
- `RelayDockerBackend(relay_id)`: sends the argv to the relay host helper
  action `cli_runtime`, which validates it (section 6) and runs it with the
  host's Docker.
- `backend_for_client(client)` picks the backend from the service.

The pools receive the backend at container start and keep it on the
container state (`InteractiveContainer.docker`), so every later exec,
probe, terminal and removal goes to the same host. Pools stop calling
`docker_cmd()` directly; a source-check test enforces it for the migrated
pools.

`docker cp` of runtime files becomes `cp_in(container, tar_bytes, dest)`:
the backend streams a tar archive (relay: base64 chunks over the existing
binary channel) and the helper extracts it with `docker cp - name:dest`.

## 5. Session view on the relay host

The CLI session directory stays authoritative on the server. The relay
container already mounts it through the inverse FS protocol
(`docs/relay_server_fs.md`, `sfs.*`): `/cc_sessions` is the owner's union of
Claude/Codex/Gemini slots, read-write, path-confined to that user.

The CLI container mounts the same view itself, so no host directory, bind
propagation or host FUSE is involved (works under Docker Desktop and WSL):

- the image ships `fuse3` and `pyfuse3`/`trio` (as the relay image does) and
  the runtime bundle carries `pawflow_relay` (already copied into CLI
  containers today);
- before starting the CLI, the pool runs as root in the container
  `python3 -m pawflow_relay.runtime_fs_mount` (new), which mounts the
  existing combined `sfs`/`ffs`/`skfs` FUSE operations
  (`pawflow_relay/server_fs_mount.py`) at `/cc_sessions_host/<user>`,
  `/filestore` and `/skills`;
- its `ServerFsClient` transport is a WebSocket to a new server endpoint
  `/ws/runtime-fs/<runtime_id>` reached through the reverse tunnel
  (section 7), authenticated by a runtime token minted per container
  (user, conversation, agent, expiry) and served by the existing
  `RelayServerFs`/FileStore/skills handlers bound to that user;
- the container needs `--device /dev/fuse` (the CCI pool already adds
  `--cap-add SYS_ADMIN`).

The container then sees `/cc_sessions_host/<user>/<conv>/<agent>/...` as on
the server; the CCI `mount --bind <user slot> /cc_sessions` and uid rules are
unchanged. The view only contains the runtime owner's slots (existing `sfs`
sandbox).

The runtime token also names the **view** the container may mount, and the
server maps that name to fixed roots (no path travels in the token or on
the wire):

| View | Roots served under `/cc_sessions_host/<user>` |
|---|---|
| `sessions` | union of the Claude/Codex/Gemini CLI session slots |
| `antigravity` | the Antigravity pool tree (`runtime/sessions/antigravity-observer`) |
| `opencode` | one OpenCode auth home and one runtime directory (scope `<home digest>:<runtime digest>`) |
| `native-acp` | one native CLI home (scope `<digest>`, or `opencode:<digest>`) |

The token's signed `scope` carries only digests; the server derives the
exact directories from them (`services/runtime_fs_endpoint.session_view_roots`),
served as one union view (`RelayServerFs(slots=...)`). The view serves
files, not symlinks, so a relay-hosted OpenCode runtime shares the home's
`auth.json` by **hard link** in its own runtime directory (its revision
includes the execution relay, so server and relay runtimes never share a
directory). In the container the view is mounted at `/opencode-home` and
`/opencode-runtime` links to it (the two trees do not overlap).

Antigravity containers mount the `antigravity` view, so their workdir, the
observer proxy log and its certificates live where the server already
reads them; the proxy log written in the container reaches the server
through the view. In MITM mode without egress, the backend IPs handed to
the observer proxy are still resolved by the server.

The mount agent writes a sentinel (`/run/pawflow-fs-ready`) once the three
mounts answer; the pool waits for it before starting the CLI and fails the
start otherwise. A lost tunnel turns into EIO inside the container, never an
empty directory.

## 6. Host helper policy (`cli_runtime` action)

Implemented: `pawflow_relay/_host_cli_runtime.py`, policy in
`pawflow_relay/cli_runtime_policy.py` (the single copy the server's
`RelayDockerBackend` and the relay both import). The server sends
`cli_runtime {argv, server_id, env, timeout}` with `local=true`; the host
helper accepts it only with `--allow-local --allow-exec`, validates the
argv again and runs `docker <argv>` without a shell, with only the
variables the argv names (`-e NAME`). On the relay no bind mount is
accepted at all (`mount_roots=()`): relay-hosted containers mount their
session view themselves (section 5).

The helper never runs a shell. It accepts an argv whose first element is a
Docker verb from an allowlist and validates it:

- `run`: requires `--label org.pawflow.spawned=1` and
  `org.pawflow.server-id=<this relay's server>`; image must match the
  relay's allowed image prefix (default `pawflow-claude-code:`); `-v`
  sources limited to the session view root, the relay's own workspace
  roots and the skill/filestore views; refuses `--privileged`, `--pid`,
  `--network host`, `--device` other than `/dev/fuse`, `--cap-add` other
  than `SYS_ADMIN`, `-v /var/run/docker.sock`.
- `exec`, `cp`, `inspect`, `rm`, `logs`, `kill`: every target container
  must carry `org.pawflow.spawned=1` and this server's
  `org.pawflow.server-id` (checked with `docker inspect` first); otherwise
  the command is not run and returns exit code 1.
- `ps` must filter on `label=org.pawflow.spawned=1`; `image inspect` is
  read-only.

Every action is logged by the relay with its argv (secrets come as `-e NAME`
references, values in the request environment, never in argv).

## 7. Container to PawFlow

CLI containers call back the server (MCP tool bridge, CCI event service,
egress proxy, relay-proxy) on `host.docker.internal:<main port>`. On a relay
host that address is not PawFlow, so the relay runs a **reverse tunnel**:

- the relay process itself listens on `PAWFLOW_RELAY_RUNTIME_PORT` (default
  19995) while runtime containers exist;
- containers reach it as `pawflow-runtime:19995`, an `--add-host` entry the
  pool adds: the relay container's bridge IP for a Docker relay (CLI
  containers start on the same default bridge, under Docker Desktop as on
  Linux), or `host-gateway` for a native relay process (Docker Desktop maps
  it to the host; on Linux it is the bridge gateway, and the native relay
  binds the listener there);
- each accepted connection is announced to the server (`rt_open`, binary
  channel `CHANNEL_RUNTIME`), the inverse of the egress tunnel;
- the server does **not** reconnect to itself over loopback (that would make
  every tunneled request look like 127.0.0.1). It creates a socket pair and
  hands one end to its HTTP server with the synthetic client address
  `runtime:<relay_id>`; `is_private_ip` stays false for it, and the
  private-only routes a CLI container uses (tool relay WebSocket, CCI event
  service, egress CONNECT, relay-proxy) accept that address explicitly,
  each still requiring its own token;
- the TLS layer is the listener's own (the pair end goes through the same
  wrap as an accepted socket), so containers keep using `https://`/`wss://`
  with `PAWFLOW_RELAY_INSECURE`/`NODE_TLS_REJECT_UNAUTHORIZED` as today on
  the internal hop.

The launch code builds container URLs with a `runtime_host()` helper:
`get_host_ip()` and the main port for local execution,
`pawflow-runtime:19995` for relay execution.

### Process streams (dial-back)

Stream providers keep a `docker exec -i` open for a whole turn. On a relay
host the pools get the same `Popen` API through a dial-back stream
(`core/cli_runtime/relay_stdio.py`, decision 2026-12-17, option B), with
no new relay channel:

1. `registry.docker_popen` sees a `docker exec` on a relay-bound container
   and calls `relay_stdio.launch`: it registers a stream (id and a
   single-use secret) and returns a `RelayStdioProcess` whose
   `stdin`/`stdout`/`stderr` are real OS pipes (text mode, `bufsize`,
   `stderr=STDOUT` as with `Popen`);
2. it runs on the relay (`cli_runtime`) `docker exec -d <options without
   -i/-t> -e PAWFLOW_STDIO_TOKEN <name> python3
   /opt/pawflow/pawflow_relay/stdio_dialback.py --url
   wss://pawflow-runtime:<port>/ws/runtime-stdio/<id> -- <command>`; the
   secret travels by name in the request environment;
3. the dial-back agent (`pawflow_relay/stdio_dialback.py`) connects back
   through the runtime tunnel, registers with the secret
   (`services/runtime_stdio_endpoint.py`, private-only route, one use) and
   runs the command in its own session.

Frames: binary, first byte `0` stdin, `1` stdout, `2` stderr; text JSON
control `started {pid}` and `exit {code}` (container to PawFlow),
`stdin_eof` and `signal {signal}` (PawFlow to container). `kill()` and
`terminate()` behave like killing the local `docker exec` client: the
process reads as dead at once (pipes closed, `returncode = -signal`) and
the signal goes to the command's process group. A stream lost without an
exit reads as exit code 255; a dial-back agent that loses PawFlow kills its
command. A command that does not connect back within 30 s fails the start.

On every relay Docker command, `-e NAME=value` options are moved into the
request environment (`split_env_values`): values never appear in an argv
the relay runs or logs.

The stream pools (`core/cli_runtime/pool_relay.py`) start a fresh
container on the relay for each acquire (no ready pool there), with the
pool's limits and user but no bind mount: the compatibility workspace
mount (`PAWFLOW_CLI_WORKSPACE_MOUNT`) does not apply on a relay, `/skills`
and `/filestore` come from the session view. PawFlow URLs in the launch
environment and arguments, `.mcp.json` (Claude Code), `.codex/config.toml`
(Codex) and `.gemini/settings.json` plus the ACP `session/new` /
`session/load` MCP specs (Gemini) point at the relay tunnel. The hard kill
of `claude -p` (`kill -9 -<pgid>` in the container) is routed to the relay.

Native ACP agents (`cursor-acp`, `grok-build-acp`) on a relay:

- `acp_cwd` and `acp_additional_directories` are relay workspace paths
  (under the relay's `root`, normally `/workspace`), validated as paths,
  never resolved on the server;
- the container binds them from the relay's `host_root` at the same paths
  (`RelayRuntime.host_path`); bind mounts are accepted only under that
  root, by the server policy (`mount_roots = (host_root,)`) and again by
  the relay host helper (its own directory);
- the CLI home comes from the `native-acp` view at `/native-home`; the
  container keeps `SYS_ADMIN` for that FUSE mount (the CLI runs as the
  configured user; `--cap-drop ALL` and `no-new-privileges` of the server
  runtime do not apply on a relay);
- the agent runs through `docker exec` and a dial-back stream;
  `core/acp/relay_process_session.RelayAcpProcessSession` wraps the stream's
  pipes as the asyncio streams of the ACP SDK connection;
- the image must match the relay's allowed prefix (`pawflow-claude-code:`).

## 8. Terminal viewer and prompt injection

- Prompt injection, probes and tmux control are short `docker exec`
  commands: they go through the backend unchanged.
- The webchat terminal uses the relay terminal channel
  (`open_local_terminal`) with the argv
  `docker exec -it <name> tmux attach -t pawflow` validated by the same
  policy, instead of a server-side `docker exec -i` pipe.

## 9. Lifecycle and failure

- Relay disconnect: running containers keep running on the host; the pool
  marks the session unreachable and the turn fails with a relay error. On
  reconnect, `ps` by labels re-adopts them.
- Server restart: the relay reaps containers labelled with this server id
  whose session is unknown after a grace period (same promise as the local
  reaper: nothing outlives its owner).
- Credentials: OAuth refresh stays on the server; files are written through
  the session view, so the container sees them like today.

## 10. Work packages

1. `DockerBackend` (local and relay, argv policy accepting POSIX and
   Windows host paths) and migration of the CCI and Codex interactive pools
   to it; source-check test. No behavior change on the server.
2. Reverse runtime tunnel (host helper listener with Desktop/native bind
   detection, `rt_open`, server pump, runtime-tunnel tagging) and
   `runtime_host()`.
3. In-container session view: image (`fuse3`, `pyfuse3`, `trio`),
   `pawflow_relay.runtime_fs_mount`, `/ws/runtime-fs` endpoint and runtime
   token, sentinel wait.
4. Relay-side `cli_runtime` host action enforcing the policy (hardening).
5. Service field, backend selection, terminal over the relay channel,
   reconnect adoption; CC interactive end to end on a Linux relay.
6. Remaining interactive providers and hosted MCP agents; then the stream
   providers (section 1, step 3).
7. Docs (`LLM_EGRESS_RELAY.md` cross-link, `llm_providers.md`, relay docs),
   README, website.

## 11. Tests

- Policy: every refused flag and verb; labels required; image prefix.
- Backend parity: the CCI start sequence produces the same argv on both
  backends, the relay one carrying it in a `cli_runtime` request.
- Session view: start fails when the sentinel is missing.
- Tunnel: tagged connections fail private-only checks without a token and
  reach only the allowed routes.
- Live: a VPS relay with Docker runs a `claude-code-interactive` turn, its
  terminal, a server restart, a relay restart.
