# Hosted MCP Agents — Implementation Plan

Status: **implemented** (reference: [HOSTED_MCP_AGENTS.md](HOSTED_MCP_AGENTS.md)).
Decisions 2026-12-17 (Quentin):
provider names `hosted_*`; Pi, JCode and Hermes are added to the CLI image;
workspace mounts follow the existing CLI rule (see §6); the hosted client can
route its traffic through an egress relay (`docs/LLM_EGRESS_RELAY.md`).

## 1. Goal

Today an `external_mcp` agent runs on the user's machine: the user publishes
the conversation for the agent, installs `pawflow-mcp-client`, and launches
the client (Claude Code, Codex, Agy, OpenCode, JCode, Pi, Hermes) with the
generated launcher. A *hosted* MCP agent is the same runtime, but PawFlow
owns the machine:

1. The user creates an LLM service with a `hosted_<client>` provider.
2. An agent bound to that service gets **Start / Stop / Status / Terminal**
   actions in the UI.
3. **Start** launches the client in a Docker container, wired to the agent's
   publication (MCP in) and with its lifecycle hooks/plugins (MCP out).
4. **Terminal** opens the container's tmux in the webchat; the user logs the
   client in (OAuth, API key) there, once per isolated client home.
5. The agent is then used from the webchat like any `external_mcp` agent:
   prompts, delegates and inbox notices are injected into its terminal and
   its answers come back through `send_agent_message`.

No PawFlow LLM ever runs for this agent (the `external_mcp` rule).

## 2. Relation to existing runtimes

| Runtime | Who drives turns | Observation | Clients |
|---|---|---|---|
| CLI providers (`claude-code-interactive`, ...) | PawFlow | MITM SSE | cc, codex, agy |
| Managed MCP (`cc_mcp`, `codex_mcp`, `agy_mcp`) | PawFlow | native hooks | cc, codex, agy |
| `external_mcp` (user machine) | the client | client hooks/plugins | 7 installer clients |
| **hosted MCP (`hosted_*`)** | the client | client hooks/plugins | 7 installer clients |

The hosted runtime reuses the `external_mcp` contract unchanged; only the
place where the client runs and who starts it change.

## 3. Providers and service configuration

Providers: `hosted_cc`, `hosted_codex`, `hosted_agy`, `hosted_opencode`,
`hosted_jcode`, `hosted_pi`, `hosted_hermes` (one per installer client key).

Service fields:

| Field | Meaning |
|---|---|
| `model` | Passed to the client launch command when the client accepts one. |
| `cli_environment` | Existing multiline `NAME=value` block (`core/cli_process_config.py`). |
| `egress_relay`, `egress_relay_local`, `egress_fallback` | Egress (`core/llm_egress.py`). |
| `hosted_readonly`, `hosted_allow_exec` | Relay permissions of the bridge, as in the installer. |

A hosted service is not callable as an LLM: `LLMClient` refuses a chat call
on a `hosted_*` provider with an explicit error. Binding an agent to such a
service sets its effective `runtime_kind` to `external_mcp` (validated by
`core/agent_feature_flags.py`).

## 4. Lifecycle

New module `core/hosted_mcp_pool.py`, one container per
(user, conversation, agent), modeled on `InteractiveClaudeCodePool`.

**Start**

1. Ensure the agent's publication (`MCPServerStore.configure`) exists and is
   enabled; create it with the default `api` exposure when missing.
2. Mint a fresh publication key (`create_key`, label `hosted`) and revoke the
   previous hosted key of that publication. The raw key goes only into the
   container's private profile.
3. Spawn the container (image `pawflow-claude-code`, labels, `--init`,
   `host.docker.internal:host-gateway`), copy the bridge runtime
   (`pawflow_relay`, `scripts/mcp-client-*.py`).
4. Generate the session bundle inside the container with the installer's
   `install(InstallRequest(...))` for that single client, `relay_dir` =
   `/workspace` (mounted) or the isolated home workdir.
5. Start the launcher in a tmux session `pawflow`; the bridge claims the CLI
   lease (`claim_client`) and registers the tmux terminal (`set_terminal`).
6. Proxy environment when egress is configured:
   `container_proxy_env(..., extra_no_proxy=[PawFlow host])` so the bridge
   reaches PawFlow directly while the client's vendor traffic uses the relay.

**Status** (`stopped`, `starting`, `running`, `ready`, `error`): container
alive + tmux alive + publication lease fresh with `terminal_ready`. Whether
the client is logged in is not detectable generically; the UI says so and
offers the terminal.

**Stop**: release the lease (`release_client`), clear the terminal, revoke
the hosted key, remove the container. Client homes (logins) persist in the
session directory across Stop/Start.

**Server restart**: reattach running containers by label, like the CCI pool;
the bridge already survives a server restart.

## 5. Terminal and login

The webchat tmux viewer used for interactive CLI containers
(`tasks/ai/actions/_sf_k6.py`, `tmux attach-session -t pawflow`) is reused.
The agent card shows **Terminal** whenever the container runs. Logins happen
in the client itself; the client home lives under the conversation's CLI
session directory so it survives container replacement.

## 6. Workspace

`core/cli_workspace_mounts.build_cli_workspace_mount_args` is reused:

- default relay on the server host: its folder is mounted at `/workspace`;
- remote relay: the client works in its isolated workdir, and reaches the
  user's files through PawFlow tools over MCP (which route to the relay).

Mounting a remote relay is `docs/RELAY_WORKSPACE_FS_PLAN.md` (not
implemented); hosted agents need no change when it lands.

## 7. Image

Add Pi, JCode and Hermes to `docker/claude-code/Dockerfile` with pinned
versions passed as build args (same pattern as the other CLIs), and extend
`stamp_versions.sh` / `resolve_native_versions.cjs` accordingly.

## 8. UI

- Service editor: the seven `hosted_*` providers and the fields of §3.
- Agent card (agents bound to a hosted service): Start, Stop, Status badge,
  Terminal. Start/Stop are async actions with progress, never blocking.
- The publish dialog shows hosted publications as managed by PawFlow.

## 9. Security

- The hosted key is never shown, logged or returned; it lives in the
  container profile only and is revoked on Stop.
- One lease per publication still applies: a local client and a hosted
  client cannot run against the same publication at once (409).
- The container runs the client as the unprivileged run uid, like CCI.

## 10. Work packages

1. Image: Pi, JCode, Hermes.
2. Providers + service schema + `runtime_kind` binding + refusal of LLM calls.
3. `HostedMcpPool`: start/stop/status/reattach, key rotation, bundle
   generation, tmux launch, egress env.
4. HTTP actions + UI (agent card, service editor, terminal).
5. Docs (`PUBLISHED_MCP_SERVER.md`, `MCP_CLIENT_INSTALLER.md`, this file).

## 11. Tests

- Pool: start writes the bundle for exactly one client, rotates the key,
  registers the terminal; stop revokes the key and releases the lease;
  egress env keeps the PawFlow host in `NO_PROXY`.
- Provider: chat call on `hosted_*` raises; agent binding yields
  `external_mcp`.
- Reattach after restart; Status states.
- Live validation on the VPS for each client: start, login in terminal,
  webchat prompt answered, delegate result delivered.
