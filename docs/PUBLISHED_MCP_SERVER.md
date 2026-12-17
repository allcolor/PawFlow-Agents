# Published Conversation MCP Servers

PawFlow can publish multiple attached agents from one existing conversation as
independent authenticated inbound MCP servers. This is separate from the MCP Repository:
repository entries are outbound servers consumed by PawFlow, while a published
conversation exposes PawFlow tools to Claude Code, Codex, Gemini CLI/Agy,
OpenCode, JCode, Pi, Hermes, and other MCP clients.

The client can also run on the PawFlow server itself: bind the agent to a
`hosted_*` LLM service and use its **Start / Stop / Terminal** controls. See
[Hosted MCP agents](HOSTED_MCP_AGENTS.md); the publication, lease and
terminal contract below are unchanged.

## Publish a conversation

1. Select the conversation in the chat UI.
2. Open **Resources → MCP Repository**.
3. Select **Publish/configure this conversation**.
4. Choose an agent already attached to the conversation and save. Repeat with
   another agent to create another publication for the same conversation.
   Select how image-producing tools such as `see` return their results:
   **Native MCP images** sends images to the external client's active model;
   **Text descriptions** uses the published agent's vision-capable LLM or its
   configured delegated `vision_llm_service` and returns text only.
5. Create an API key for that agent publication and copy it immediately. PawFlow stores only its SHA-256
   hash and never displays the raw key again.
6. Copy the endpoint and CLI configuration from the dialog.

Only the conversation owner can configure publications, create or revoke keys,
enable or disable an endpoint, or delete it. Each agent publication has its own
opaque endpoint, keys, tool allowlist, client lease, and terminal registration.
The conversation and its normal agent/relay controls remain visible and usable.

## Store failure isolation and recovery

Published-server configuration and hashed API keys are stored in
`data/system/mcp_servers.sqlite3`. PawFlow runs `PRAGMA quick_check` before any
schema initialization or migration. If SQLite cannot open the database, or the
check reports corruption, the published-MCP store becomes unavailable for the
rest of that server process. Healthy connections use WAL journaling,
`synchronous=FULL`, and `cell_size_check=ON`; WAL keeps commit-time page writes
in the log, but is a mitigation rather than proof of the physical corruption
source. See [SQLite corruption diagnostics](SQLITE_CORRUPTION_DIAGNOSTICS.md)
for the opt-in, fail-fast bootstrap canary:

- MCP authentication fails closed and publication-management actions return
  HTTP 503;
- inbound MCP routes and the CLI-lease sweeper are not started;
- ordinary HTTP listeners, webchat, non-MCP agents, and unrelated flows
  continue to restore;
- the database, `-wal`, and `-shm` files are never deleted, replaced, or
  recreated automatically.

One CRITICAL log records the database path plus the size, modification time,
and SHA-256 of every preserved artifact that exists. Repeated listener probes
and lease sweeps do not retry the failed store or repeat the alert. Stop PawFlow
before an administrator replaces the file with a separately recovered database
that passes both `PRAGMA integrity_check` and `PRAGMA foreign_key_check`, then
restart the server. Never repair or initialize an empty database over the
preserved evidence.

The local CLI sends a heartbeat every 30 seconds and its lease expires after
120 seconds. The cleanup sweeper therefore runs at most once per lease TTL,
starts only while at least one lease exists, and stops again after the last
lease is released or expires. An idle sweep performs a read probe only;
`BEGIN IMMEDIATE` is acquired only after an expired lease candidate is found
and rechecked under the write lock.

Once published, the MCP Repository section shows one status row per published
agent — *Published as MCP — agent `<name>` (`<n>` keys)*, or a disabled
variant when that endpoint is switched off. Selecting a row reopens that
agent's configuration; choosing an unpublished agent in the dialog creates an
additional publication without replacing or disconnecting the existing ones.

Every published tool carries MCP behavior annotations (`readOnlyHint`,
`destructiveHint`, `idempotentHint`, `openWorldHint`). Clients such as ChatGPT
treat unannotated tools as unrestricted write actions and may refuse to invoke
them in restricted surfaces; the context/schema readers are declared read-only,
the two send tools as idempotent non-destructive writes, and `use_tool` as a
potentially destructive open-world action.

The endpoint is:

```text
https://pawflow.example/mcp/<opaque-server-id>
```

Requests require both deployment layers when Private Gateway is configured:

```text
Authorization: Bearer <PAWFLOW_MCP_API_KEY>
X-PawFlow-Gateway-Key: <PAWFLOW_GATEWAY_KEY>
```

The API key selects exactly one published conversation and agent. Each tool call
runs with the conversation owner's identity and that agent's configuration,
through the normal PawFlow approval gate, hooks, secret resolution, redaction,
and tool metrics. The selected agent is a capability profile, not the caller:
the MCP client owns the call and receives its result. Calls and results are
appended to the ordinary conversation transcript as display-only audit rows —
every `tools/call` (context reads and schema discovery included), rendered
like a normal agent's tool calls; they are not injected into the selected
agent's context. `get_initial_context` results are audited as a compact
summary (size and cursor), never the full document.

Context reads are bounded. A published agent never runs the PawFlow agent
loop, so its own context file is never compacted; reading it (or the full
transcript) for every bootstrap once produced a 318 MB document and pushed the
server to an OOM kill on an 8.5 GB multi-agent conversation. The context tools
therefore read only the summary pyramid plus a bounded transcript tail — the
same source PawFlow compaction uses.

If the publication exposes `read_history`, the bootstrap sends a 2,000-character
preview for large tool results before the latest user input. The preview points
to the original transcript message and its next character offset. Publications
that restrict history access keep the original tool text.

Bootstrap retains public replies and the agent's own outgoing delegation
history. Incoming delegate content stays in the inbox. A writable publication
shows a fresh metadata-only notice while work is pending and omits stored notices
from the transcript tail.

`delegate` and `flash_delegate` remain asynchronous inside PawFlow. How their
result reaches the MCP client depends on whether the client has a return
channel (a registered client terminal, `terminal_ready`):

- **With a return channel**, the client operates the published agent itself,
  so its delegate is the agent's own delegate. The `tools/call` returns the
  delegate acknowledgement (task ids) at once, exactly as for a PawFlow agent.
  The result reaches the agent as an ordinary `delegate_reply`; the poller
  injects the inbox notice into the client's terminal, and the client reads
  the result with `read_inbox`. Holding the call open instead froze the
  client for the whole delegated run.
- **Without a return channel**, nothing could ever wake the client, so the
  adapter keeps the originating `tools/call` open until every delegated task
  has produced its final result. A client may therefore delegate to the
  selected published agent itself. The answer is returned to the MCP client,
  not injected into or used to wake the capability-profile agent.

The same ownership rule applies when a running call is detached with PawFlow's
**Background** control. PawFlow stops treating the operation as foreground UI
work, while the originating MCP request remains subscribed to the real late
result. The placeholder is never returned as the final MCP result. Replaying
the same request id in the same MCP session reuses the call and its retained
result instead of starting another operation.

Native image output is the default and does not invoke PawFlow's LLM. In text
description mode, only image-producing tool results invoke the configured
vision service. The call fails explicitly if the published agent has no usable
vision service. PawFlow persists the ordinary text and compact image metadata
in the conversation transcript, never inline image base64 payloads.

Every `tools/call` response contains MCP content blocks. Native text, image,
audio, resource-link, and embedded-resource blocks are forwarded only when
their required fields are valid; other structured Python results are serialized
as JSON in one text block. Invalid dynamic input schemas are replaced by a
valid empty-object schema so one broken tool cannot invalidate `tools/list`;
tool names outside MCP's 1–128-character ASCII identifier grammar are omitted.
Malformed calls and unknown tools produce JSON-RPC invalid-parameter errors;
tool, approval, hook, runtime, and upstream MCP failures set `isError=true`
instead of appearing as successful results.

## Web connectors (URL-key access)

Web clients such as ChatGPT and Claude support OAuth or a no-authentication
remote MCP URL, but cannot send PawFlow's `Authorization` header. For those
clients a publication can issue **connector keys** (prefix `pfmcc_`), which
embed the credential in the endpoint URL instead:

```text
https://pawflow.example/mcp/<opaque-server-id>/k/<pfmcc-connector-key>
```

Setup:

1. In the publish dialog, use **ChatGPT connector → Create connector key**.
   The full URL (with the embedded key) is shown once; PawFlow stores only
   the key's SHA-256 hash.
2. Add the URL as a custom remote MCP connector without an OAuth client ID.
   ChatGPT exposes this under developer-mode apps; Claude exposes it under
   **Customize → Connectors**.
3. Copy the **Bootstrap prompt** from the same dialog section and paste it as
   the first message of the external client's conversation. It instructs the remote
   model to load the PawFlow context (`get_initial_context`), call
   `read_inbox` at the start of every turn (delegate results and other
   PawFlow work wait there), persist both sides of the dialogue
   (`send_user_message` / `send_agent_message` with idempotent `message_id`s),
   discover tools lazily (`get_tool_schema` → `use_tool`), and respect the
   one-way limits. The client answers "Ready — PawFlow context loaded" once
   bootstrapped. The prompt is generic: it works for any one-way MCP client,
   not only ChatGPT.

Connector routes are exempt from the Private Gateway challenge (connector
clients cannot send `X-PawFlow-Gateway-Key`); the embedded key is the sole
credential, like a provider callback URL. They are also exempt from the
cross-authority `Origin` rejection (ChatGPT sends `Origin: https://chatgpt.com`;
the DNS-rebinding defense stays on Bearer routes, where the browser is the
threat model), and they tolerate session loss: a connector request with a
missing or stale `Mcp-Session-Id` gets a fresh synthesized session instead of
a 404, because one-way clients replay stale sessions instead of
re-initializing and then surface the 404 as "Resource not found" before
disabling the whole connector. Every published-MCP request is logged at INFO
level (`[published-mcp]`, key redacted) for diagnosis.

PawFlow negotiates the legacy Streamable HTTP protocol revisions used by web
connectors through `2025-11-25`. A client requesting a different legacy
revision receives `2025-11-25`, the newest handshake-based revision PawFlow
supports. The stateless `2026-07-28` protocol is a separate transport-era
migration and is not selected by an `initialize` request.

Key kinds never cross surfaces: a connector key is only valid as the URL path
segment and is rejected as a Bearer header; a regular API key is only valid as
a Bearer header and is rejected in the path. Revoking a connector key closes
the URL immediately. PawFlow redacts the key segment from its own HTTP logs,
but the URL is still a secret — treat it like an API key, and prefer a tool
allowlist (below) for third-party clients.

This mechanism is transitional: it will be replaced by a spec-compliant OAuth
authorization server (see `CHATGPT_CONNECTOR_PLAN.md`), at which point
connector keys and the `/k/` routes are removed.

## Scheduling tools and one-way clients

`schedule_continuation` and `ScheduleWakeup` promise an autonomous resume,
which needs a return channel to the external client. When the publication has
no registered client terminal, `use_tool` refuses them with an explicit error
instead of scheduling a wake the client could never observe. The refusal
lifts automatically while a client terminal is registered.

Independently, the agent poller never runs an `external_mcp` agent's
scheduled wake through PawFlow's internal LLM loop. The wake is persisted to
the conversation and stored as a `scheduled_wakeup` item in the agent's
inbox, like for any agent. The client terminal, when one is available,
receives only the inbox notice (`[PawFlow inbox: ACTION REQUIRED] ...`); the
agent reads the items with `read_inbox`. The notice is recorded as delivered
only after the injection succeeded, so a failed paste is delivered with the
next notice.

## Inbox instead of per-turn polling

A published agent does not poll for context updates: every non-user message
(delegate messages and results, background results, scheduled wake-ups)
waits in its inbox, and the imperative inbox notice is the delivery
channel. `get_context_updates` is retired: it is no longer advertised by
`tools/list`, and a stale session that still calls it receives only the
current inbox notice plus a `read_inbox` instruction (recorded as
delivered — one poll, one notice, no transcript pull). The bootstrap
contract of `get_initial_context` tells the client to call `read_inbox`
whenever the notice appears (a client without a return channel calls it
once at the start of each turn). `read_inbox` is always part of a
restricted tool allowlist.

## Tool allowlist

Each publication can restrict which PawFlow tools it exposes. The allowlist is
edited in the publish dialog (comma-separated tool names; empty means every
tool) and stored per publication. It applies to both Bearer and connector
traffic: `get_tool_schema` lists and describes only allowlisted tools, and
`use_tool` refuses excluded tools with an explicit error. The conversation
transport tools below are not subject to the allowlist; the read-only
exposure modes are the only thing that removes any of them. Allowlist matching
is case-insensitive while `tools/list` preserves each tool's canonical name.

## Exposure modes

Each publication has one of four exposure modes, chosen in the publish dialog
and stored per publication:

| Mode | Advertised surface |
|---|---|
| `api` | The six meta tools; every PawFlow tool is reached through the `use_tool` gateway. |
| `full` | The four conversation transport tools plus every PawFlow tool as a first-class MCP tool with its real behavior annotations; the `use_tool`/`get_tool_schema` shims are dropped. |
| `api_readonly` | The `api` surface minus `send_user_message`/`send_agent_message`; `get_tool_schema` lists and `use_tool` executes only read-only tools, and `use_tool` is honestly annotated `readOnlyHint: true`. |
| `full_readonly` | The `full` surface reduced to `get_initial_context` and the read-only PawFlow tools. |

Read-only status comes from `ToolApprovalGate.READ_ONLY_ALLOWED`, the same
source of truth as tool approval. The read-only modes enforce the restriction
at execution time as well as at `tools/list` time: a direct or gateway call to
a write tool — the messaging transport tools included — returns an explicit
error and never reaches the runtime.

The read-only modes exist because some clients (ChatGPT plans that gate write
actions) disable the entire connector for a conversation the moment the model
merely *attempts* a write-annotated tool, which kills the read tools too. A
read-only publication never advertises a write tool, so the client model can
never trigger that shutdown. The allowlist composes with every mode: in the
read-only modes a tool must be both allowlisted and read-only to appear.

The `get_initial_context` Bootstrap Contract and the one-way connector prompt
are mode-aware: writable publications instruct the client to persist messages
with `send_user_message`/`send_agent_message`, while read-only publications
instruct it to never attempt message persistence and to use only the
advertised tools — an instruction to call an unexposed write tool is exactly
what would make a restricted client attempt one.

## Conversation transport tools

Published servers expose four direct conversation tools in addition to
`get_tool_schema` and `use_tool`:

| Tool | Contract |
|---|---|
| `get_initial_context` | Returns the bootstrap document a normal agent gets after compaction — system instructions, the conversation's summary pyramid, and the recent transcript tail (last 250 rows, personalized for the agent) — plus its current `seq` cursor. Never the full conversation. |
| `send_user_message` | Canonically persists a local client prompt with a required `message_id`. |
| `send_agent_message` | Canonically persists the external agent's response with a required `message_id`. |

`get_context_updates` is retired and no longer listed: context updates ride
the inbox notice (`read_inbox`). A stale client that still calls it gets the
pending notice and a `read_inbox` instruction — never a transcript pull.

Both write tools are durably idempotent: the duplicate check and append occur
under the conversation lock. A retry with the same `message_id` reports the
existing write and does not publish a second webchat event.

The release launcher wires these tools to client lifecycle hooks. Each client
keeps a locked local `seq` cursor. Server-injected prompts carry a short-lived
`message_id`/SHA-256 marker written before terminal submission, so the prompt
hook injects other context updates while excluding and not repersisting the
prompt already stored by webchat ingress.

## Local stdio bridge

For client workstations, download `pawflow-mcp-client-VERSION.zip` or
`pawflow-mcp-client-VERSION.tar.gz` from the release. Its guided Windows,
Linux, and macOS installer configures Claude Code, Codex, Agy, OpenCode, JCode,
Pi, and Hermes, stores both keys in one private local profile, and writes
secret-free session entries and plugins.
See [PawFlow MCP Client Installer](MCP_CLIENT_INSTALLER.md).

Developers with a full PawFlow checkout can also use the `pawflow-mcp`
console command directly. The bridge proxies stdio JSON-RPC to the Streamable
HTTP endpoint and shares the CLI's selected project directory through a normal
PawFlow relay.

The stdio channel is always UTF-8, as MCP stdio requires: the bridge
reconfigures its stdin, stdout and stderr at startup. On Windows a piped stdio
otherwise defaults to the ANSI code page (cp1252), so the first reply holding a
character outside it (an arrow, an em dash, an emoji — typical in
`get_initial_context`) raised `UnicodeEncodeError` in the call thread, the
reply was never written, and the client waited on it forever.

The bridge survives a PawFlow server restart, so the CLI does not have to be
relaunched. The server keeps MCP sessions in memory and answers a session it
no longer knows with HTTP 404 `MCP session not found`; a stdio client never
sees that session and cannot open a new one. The bridge keeps the client's
`initialize` message, replays it (with its own request id) followed by
`notifications/initialized` on that 404, and then sends the failed message
once more. While the server is down, a refused connection or a proxy's
502/503 is retried with backoff (1 s doubling to 15 s) for up to 120 seconds.
Every retried request is one the server did not process, so no tool call
runs twice; other errors, including 504, are returned to the client as
before. The relay heartbeat also reconnects the relay when its process has
exited or when PawFlow reports the lease released, and leaves a lease held by
another client alone. The bridge runs on the CLI's machine: a server hotpatch
does not update it.

A JSON-RPC notification (a message without `id`) never gets a response from
the bridge, even when forwarding it fails: the failure is logged on stderr.
Answering a failed notification with `"id": null` made Agy close the MCP
connection (`invalid request`) and refuse every later call until `/mcp`
reconnected it.

A message posted with `send_agent_message` is broadcast to the chat UI with
its stamped `ts`, which the UI needs to place the live row chronologically.
It is stored with `source = {"type": "agent", "name": <agent>, "runtime":
"external_mcp", "server_id": ...}`: the external agent speaks as an agent, so
the chat renders it in its named agent block with its metadata, and the other
agents receive it prefixed `[Agent X]:` like any member's reply (the earlier
`external_mcp_agent` type was unknown to both, so the reply floated at the
bottom of the chat and other agents read it as their own message). With
`reply_to_message_id`, the row and its `new_message` event carry
`turn_id = reply_to_message_id` and `turn_final: true`, and the `done` event
that completes the request names the row (`msg_id`, `final_msg_id`,
`all_msg_ids`, `source`); the chat reuses that row as the turn's answer
instead of rendering the response a second time.

Common environment variables:

| Variable | Required | Purpose |
|---|---:|---|
| `PAWFLOW_MCP_URL` | Yes, unless `--url` is used | Published Streamable HTTP endpoint |
| `PAWFLOW_MCP_API_KEY` | Yes | One-time-created published-server API key |
| `PAWFLOW_GATEWAY_KEY` | When Private Gateway is configured | Deployment gateway authentication |
| `PAWFLOW_RELAY_DIR` | No | Directory to share; defaults to the current directory |
| `PAWFLOW_MCP_CLIENT_NAME` | No | Human-readable CLI name |
| `PAWFLOW_RELAY_INSECURE=1` | Development only | Disable TLS verification |

Optional bridge flags are `--relay-dir`, `--client-name`, `--readonly`,
`--allow-exec`, and `--allow-service-tunnels`. The last flag enables the
existing explicitly-approved FRP service-tunnel capability on the automatic
MCP relay.

### Manual Claude Code, Gemini CLI, and Agy configuration

Use the standard JSON MCP server shape:

```json
{
  "mcpServers": {
    "pawflow": {
      "command": "pawflow-mcp",
      "args": [
        "--url",
        "https://pawflow.example/mcp/srv_example"
      ],
      "env": {
        "PAWFLOW_MCP_API_KEY": "pfmcp_example",
        "PAWFLOW_GATEWAY_KEY": "private-gateway-key"
      }
    }
  }
}
```

### Manual Codex configuration

Use the equivalent TOML entry:

```toml
[mcp_servers.pawflow]
command = "pawflow-mcp"
args = ["--url", "https://pawflow.example/mcp/srv_example"]

[mcp_servers.pawflow.env]
PAWFLOW_MCP_API_KEY = "pfmcp_example"
PAWFLOW_GATEWAY_KEY = "private-gateway-key"
```

These examples are for advanced manual setup. Keep both keys out of
source-controlled project configuration. The release installer is preferred
because its client entries contain no raw key.

## Relay lifecycle

The bridge registers its local directory and claims the conversation's CLI
lease at startup. It fails closed if either operation is rejected. It also
exposes four local MCP tools:

- `pawflow_relay_connect`
- `pawflow_relay_disconnect`
- `pawflow_relay_status`
- `pawflow_relay_reconnect`

The local bridge chooses the directory. The PawFlow server never selects or
widens the host path.

`pawflow_relay_disconnect` removes only the workspace relay; the bridge keeps
its logical CLI lease and heartbeat, so another CLI cannot start against the
same publication. `pawflow_relay_reconnect` reuses that lease. Closing the
bridge releases it.

The same lease owns an optional private terminal registration: session ID,
terminal kind, target, injection secret, and marker path. Public status returns
only readiness, session ID, and kind; it never exposes the target, secret, or
local marker path. POSIX launchers register a `tmux` pane, while Windows
launchers register an authenticated loopback console injector. Disconnect,
lease release, expiry, publication reconfiguration, and client replacement all
clear terminal routing.

In detached mode the client is started by the user and a separate
`run-client.py --attach-pid PID` (Windows) or `--attach-tmux TARGET` (POSIX)
process provides the injector. It publishes the registration in
`SESSION/detached-terminal.json`; the bridge (`--terminal-file`, set by the
generated launcher) registers it under its own lease within 5 seconds,
re-registers it when status reports `terminal_ready: false`, skips it while
another client holds the lease, and clears it when the file is removed. A
terminal passed by the launch command takes precedence over the file. The
server API is unchanged: both modes use the same `terminal` registration.

Webchat routing reuses the already-connected automatic relay and sends the
internal `mcp_terminal_inject` action only after the canonical user row has been
authorized, hooked, and persisted. This internal action is independent of the
relay's generic shell-execution permission: it can address only the terminal
target registered by the authenticated active client lease. If a published
external agent has no reachable terminal, PawFlow returns HTTP 503 instead of
starting an internal LLM for that agent.

A published server permits one active CLI instance. Starting another instance
while the first lease is fresh returns HTTP 409; use another published
conversation for another concurrent client. The bridge heartbeats every 30
seconds. PawFlow expires the lease after 120 seconds and removes the temporary
service and agent binding after a crash or lost connection.

The CLI relay is linked to the published agent with `auto_default=false`.
Registration never changes the relay selected by the user. Filesystem tool
resolution remains:

1. explicit `relay=<relay-id>` in the call;
2. agent default relay;
3. conversation default relay;
4. the only linked relay when exactly one is available;
5. ambiguity error.

Disconnecting the CLI removes its temporary relay service and binding. Disabling
or deleting the publication does the same.

## Protocol surface

The Streamable HTTP endpoint advertises five MCP tools:

- `get_tool_schema`: list PawFlow tools/families, return one full schema, or
  compare an availability-filtered routing family;
- `use_tool`: execute a named PawFlow tool with `arguments_json`.
- `get_initial_context`: the bootstrap document (system prompt, summary
  pyramid, recent personalized tail) plus its sequence cursor;
- `send_user_message` and `send_agent_message`: idempotent conversation writes.

`get_context_updates` is retired (see “Inbox instead of per-turn polling”):
updates ride the inbox notice.

The wrapper keeps the MCP tool list small while exposing the exact set available
to the bound conversation and agent. MCP sessions expire after eight hours of
inactivity. Server-initiated SSE is not currently supported; asynchronous and
background results are completed through their original `tools/call` response.

## Delegate and A2A turns into an external MCP agent

An agent configured with `runtime_kind: "external_mcp"` can be the target of a
webchat turn, a same-conversation `delegate`, a cross-conversation delegate, or
an inbound A2A request. PawFlow persists the canonical request first and injects
it into the registered terminal with that request's `msg_id`. The client hook
retains the marker and supplies it as `reply_to_message_id` when it calls
`send_agent_message` with the final response.

That correlation completes the original PawFlow runtime turn. A2A tasks receive
their terminal `done` event, ordinary delegates deliver the private result back
to their caller, and delegates started by a published MCP `tools/call` complete
that still-open call instead of waking the capability-profile agent. Response
`message_id` values remain the idempotency boundary, so a retried write does not
append or broadcast a second assistant message.

Inbound A2A publication of an `external_mcp` agent requires
`context_policy: "shared"`. An isolated A2A context has a different internal
conversation ID and therefore cannot safely reuse the terminal and context feed
bound to the published conversation; PawFlow rejects that configuration at
submission rather than routing it to the wrong context.
