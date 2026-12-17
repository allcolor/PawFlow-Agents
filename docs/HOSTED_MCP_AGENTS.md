# Hosted MCP Agents

A hosted MCP agent is an `external_mcp` agent whose MCP client runs in a
PawFlow-owned Docker container instead of on the user's machine. The client is
the real vendor CLI (Claude Code, Codex, Agy, OpenCode, JCode, Pi or Hermes)
with its own login; PawFlow never runs an LLM for this agent. It is the same
runtime as a [published conversation](PUBLISHED_MCP_SERVER.md) driven from a
local [installer bundle](MCP_CLIENT_INSTALLER.md), except that PawFlow starts
and stops the client.

Design and decisions: [HOSTED_MCP_AGENTS_PLAN.md](HOSTED_MCP_AGENTS_PLAN.md).

## Set up

1. Create an LLM service with a hosted provider:

   | Provider | Client | Binary in the image |
   |---|---|---|
   | `hosted_cc` | Claude Code | `claude` |
   | `hosted_codex` | Codex | `codex` |
   | `hosted_agy` | Antigravity | `agy` |
   | `hosted_opencode` | OpenCode | `opencode` |
   | `hosted_jcode` | JCode | `jcode` |
   | `hosted_pi` | Pi | `pi` |
   | `hosted_hermes` | Hermes | `hermes` |

2. Add an agent to the conversation with that service. Binding a hosted
   service sets the agent's `runtime_kind` to `external_mcp`.
3. The agent row in the Resources panel shows **Hosted client: state** with
   **Start**, **Stop** and **Terminal**.
4. **Start**, then **Terminal**: log the client in there (OAuth or API key)
   the first time. The login is kept for later starts.
5. Talk to the agent from the webchat like any `external_mcp` agent: prompts,
   delegates and inbox notices are typed into its terminal; its answers come
   back through `send_agent_message`.

## Service fields

A hosted service shows only these fields:

| Field | Meaning |
|---|---|
| `default_model` | Passed to clients that take a model argument: Claude Code (`--model`), Codex (`-m`). |
| `cli_environment` | Extra `NAME=value` lines for the client process (expressions allowed). `PAWFLOW_*` names are reserved. |
| `egress_relay`, `egress_relay_local`, `egress_fallback` | Send the client's vendor traffic through a relay ([LLM egress relay](LLM_EGRESS_RELAY.md)). PawFlow's own address stays in `NO_PROXY`, so the bridge always reaches PawFlow directly. |
| `docker_image`, `docker_cpu_limit`, `docker_memory_limit` | Container image (default `pawflow-claude-code:latest`) and limits. |
| `hosted_readonly` | The client's workspace relay is read-only for PawFlow tools. |
| `hosted_allow_exec` | PawFlow tools may run commands in the client's container workspace. |
| `cli_execution_relay` | Run the client's container with the Docker of this relay's host instead of the server ([RELAY_CLI_EXECUTION_PLAN.md](RELAY_CLI_EXECUTION_PLAN.md)); the work directory is then reached through the container's session view. |

A hosted service is not callable as an LLM: a chat or stream call on a
`hosted_*` provider fails with an explicit error. An agent that needs
`flash_delegate` sets `flash_delegate_llm_service` to a regular LLM service.

## Lifecycle

`core/hosted_mcp_pool.py` keeps one container per (user, conversation, agent).

**Start** (asynchronous; the UI polls the state):

1. Creates or re-enables the agent's publication (default `api` exposure).
2. Revokes the previous key labelled `hosted` and mints a new one. The raw key
   reaches the container through the Docker CLI environment and is written
   only to the client's private profile; it is never logged or returned.
3. Starts the container (labels `org.pawflow.spawned`,
   `org.pawflow.kind=hosted-mcp`) with the host work directory mounted at
   `/pawflow-hosted` and, when the agent's default relay is on the server
   host, its folder at `/workspace`.
4. Runs the standalone installer inside it, non-interactively, for exactly
   one client. Its bridge URL is PawFlow's main listener on the Docker host
   address (`PAWFLOW_RELAY_INSECURE=1` on that hop; the publication key is
   the credential).
5. Starts the client with the session launcher in the tmux session
   `pawflow` (`run-client.py --detach --tmux-session pawflow`, fixed
   220x50 grid). The bridge claims the publication's CLI lease and registers
   the `pawflow:0.0` terminal.

**States**: `stopped`, `starting`, `running` (container and tmux alive),
`ready` (the bridge holds the lease and registered its terminal), `error`
(with the message). `running` without `ready` usually means the client waits
for a login: open the terminal.

**Stop**: releases the lease when it belongs to the hosted client (terminal
target `pawflow:0.0`), removes its relay, revokes the `hosted` key and
removes the container. A local client's lease is never released by Stop.

**Server restart**: containers are reaped with the server. The agents left
running are recorded in `runtime/sessions/hosted-mcp/running.json` and
restarted in the background at boot.

## Files

Per agent, under the agent's CLI session slot
`<CLAUDE_SESSIONS_DIR>/<user>/<conversation>/<agent>/.hosted-mcp/` (served
to relay-hosted containers by their session view):

| Path | Content |
|---|---|
| `home/` | `HOME` of the client: Claude Code and other logins live here. |
| `install/` | Installer output: runtime, private profile, client homes (`codex-home`, `agy-home`, ...), `session.json`. |
| `bundle/` | Installer bundle copied from this PawFlow version at each start. |
| `workdir/` | Workspace when no server-local relay folder is mounted. |

## Workspace

The CLI workspace mount rule applies
(`core/cli_workspace_mounts.build_cli_workspace_mount_args`): a relay whose
folder is on the server host is mounted at `/workspace`; otherwise the client
works in `workdir/` and reaches the user's files through PawFlow tools over
MCP.

## Security

- Start and Stop are owner-only conversation actions; Status is read-only.
- One CLI lease per publication still applies: a hosted client does not
  start while a local client holds a fresh lease, and a local client cannot
  connect while the hosted one runs.
- The client runs as the unprivileged run uid (`PAWFLOW_RUN_UID`).

## HTTP actions

`service_flow` actions (body: `conversation_id`, `agent_name`):

| Action | Role | Result |
|---|---|---|
| `hosted_mcp_start` | owner | `{"state": "starting"}`; 409 when the service is not hosted. |
| `hosted_mcp_stop` | owner | `{"stopped": bool, "state": "stopped"}` |
| `hosted_mcp_status` | read | `{"state", "client", "error"?}` |

The terminal opens through `open_cc_interactive_terminal` with the agent's
`hosted_*` provider.

## Image

`docker/claude-code/Dockerfile` installs Pi from npm
(`@earendil-works/pi-coding-agent`) and JCode and Hermes with their official
install scripts (telemetry disabled), pinned by `build.sh` through
`PI_VERSION`, `JCODE_VERSION` and `HERMES_RELEASE`. Rebuild the image with
`bash docker/claude-code/build.sh` after updating PawFlow.
