# LLM Providers

PawFlow can run agents through direct HTTP APIs, CLI-backed coding agents,
outbound Agent Client Protocol (ACP) processes, and remote AG-UI agents. Most
backends on this page are `llmConnection` providers. The deliberate exception is
`external_agui`: it is an agent-level runtime selected on a conversation member,
but it is listed here because it replaces that member's intelligence backend in
the same user-facing provider choice.

The interactive providers, non-interactive `claude-code` transport (`claude -p`, commonly called `cc -p`), and `codex-app-server` are supported integration choices. Transport support and subscription authentication are separate: OpenAI explicitly documents ChatGPT login for [Codex app-server](https://developers.openai.com/codex/app-server/). The `claude-code` and `codex-app-server` identifiers also name the shared OAuth credential pools; these pool identifiers remain unchanged.

## Provider Types

| Provider | Mode | Typical use | Notes |
|---|---|---|---|
| `openai` | Direct API | OpenAI and OpenAI-compatible endpoints | Set `api_key`, optional `base_url`, and `default_model`. This is the generic OpenAI-compatible API surface. |
| `openai-responses` | Direct API | Endpoints speaking OpenAI's **Responses API** | Same fields as `openai`, different wire format and a different endpoint (`/responses`). See [Responses API](#responses-api). |
| `omniroute` | Explicit gateway API | OmniRoute Chat Completions and virtual routes such as `auto` | Requires an explicit `base_url`, `omniroute_auth_mode`, and `default_model`. Supports bounded routing controls, sanitized gateway metadata, and model discovery. |
| `anthropic` | Direct API | Claude API and Anthropic-compatible endpoints | Set `api_key`, optional `base_url`, and `default_model`. |
| `acp` | Outbound ACP agent process | Any configured ACP v1 agent command | PawFlow launches the command without a shell, negotiates the official ACP protocol, and exposes only explicitly enabled PawFlow MCP and client filesystem capabilities. |
| `cursor-acp` | Cursor CLI through ACP | Cursor sessions with native questions, plans, and todo updates | Uses the shared ACP engine and native CLI authentication. See [Native ACP providers](NATIVE_ACP_PROVIDERS.md). |
| `grok-build-acp` | Grok Build CLI through ACP | Grok sessions with questions, plan confirmation, and correlated completion | Uses `grok agent stdio` and native CLI authentication. See [Native ACP providers](NATIVE_ACP_PROVIDERS.md). |
| `opencode` | Managed OpenCode server, SDK v2 HTTP/SSE protocol | Stateful OpenCode agents with scoped PawFlow MCP tools | Requires OpenCode 1.14.19 or later. This is separate from OpenCode Go's generic API endpoint. |
| `antigravity-acp` | Google's official Antigravity ACP server in the `pawflow-claude-code` image | Antigravity subscription through Google's sanctioned integration surface | PawFlow is a plain ACP client of `agy_acp_server`; no vendor traffic is inspected. Logs in through the server's own OAuth or an API key. See [Antigravity ACP](ANTIGRAVITY_ACP.md). |
| `external_agui` | Remote agent runtime | An agent exposed through an AG-UI POST/SSE endpoint | Set `runtime_kind=external_agui` on the conversation member, leave `llm_service` empty, and configure `agui_service` or a direct `agui_url`. This is not an `llmConnection` provider and never falls back to one. |
| `cc_mcp` | Managed Claude Code CLI with native hooks | Claude subscription sessions without vendor-traffic interception | Reuses the Claude interactive pool and PawFlow MCP tools; final text comes from the official Stop hook. |
| `codex_mcp` | Managed Codex CLI with native hooks | Codex subscription sessions without vendor-traffic interception | Reuses the Codex interactive pool and native rollout context counters; built-in Codex tools are not observable. |
| `agy_mcp` | Managed Antigravity CLI with native hooks | Agy subscription sessions without vendor-traffic interception | Reuses the Antigravity pool; the documented `Stop` hook ends the turn and the final text is read from the transcript named by its `transcriptPath`. |
| `hosted_cc`, `hosted_codex`, `hosted_agy`, `hosted_opencode`, `hosted_jcode`, `hosted_pi`, `hosted_hermes` | Hosted MCP client (not an LLM) | Run an `external_mcp` agent's own CLI in a PawFlow container | The agent becomes `external_mcp`; PawFlow starts the client and its bridge, the user logs it in from the Terminal. Chat calls on these providers are refused. See [Hosted MCP agents](HOSTED_MCP_AGENTS.md). |
| `claude-code-interactive` | Interactive CLI container with observed provider stream | **Preferred** Claude subscription and Claude Code agent sessions | Uses the Claude Code OAuth pool by default. API-key mode can also set `api_key` and `base_url` for Anthropic-compatible endpoints. |
| `antigravity-interactive` | Interactive `agy` CLI in tmux with observed provider stream | Default Gemini subscription provider | Uses the Gemini OAuth credential pool, starts the real `agy` CLI, and routes tools through PawFlow MCP. |
| `codex-interactive` | Interactive Codex TUI in tmux with observed provider stream | **Preferred** Codex subscription and coding-agent sessions | Reuses the `codex-app-server` OAuth pool. The turn is read from a local MITM of the Responses stream. See [Codex Interactive](#codex-interactive). |
| `gemini` | Gemini CLI one-shot stream provider | Secondary Gemini CLI path, mainly when a Gemini Pro account/CLI workflow is required | Uses Gemini credentials, stream-json output, and Gemini session files. Prefer `antigravity-interactive` for normal Gemini subscription use. |
| `claude-code` | Non-interactive CLI container or subprocess (`claude -p`) | Programmatic Claude Code sessions | Supported transport; choose authentication appropriate to the integration. |
| `codex-app-server` | Codex `app-server` transport in a pooled container | Native Codex integration | Supports OpenAI API-key and ChatGPT subscription login; the identifier remains canonical for the shared Codex OAuth pool. |

Direct API providers are normal HTTP clients. CLI providers launch a provider
CLI, keep provider-specific session state, and route tools through PawFlow's
relay/MCP bridge. The managed MCP variants use official lifecycle hooks and
local CLI metadata instead of inspecting vendor traffic; their capability
matrix reports unavailable telemetry explicitly.

### Retry waits and fallback

Retryable provider failures retain the configured attempt budget in both
streaming and non-streaming calls. Each wait honors the provider's retry delay
or exponential backoff up to **300 seconds (five minutes)**. A longer delay is
capped; it does not turn the failure into a terminal error or skip remaining
attempts. After the primary attempts are exhausted, the configured fallback
model is still tried, without an extra wait after the final attempt. Existing
non-retryable errors and provider-specific retry limits retain their behavior.

Stop interrupts a retry wait immediately and prevents another attempt or
fallback call. Stateful interactive CLI providers keep their existing no-replay
contract: PawFlow does not resubmit a prompt already consumed by the CLI.

A response body that ends early counts as a transport drop, whichever layer
noticed it: the SDK markers (`responseStreamDisconnected`, `stream disconnected
before completion`) and the ones our own `http.client` streaming loops raise
(`IncompleteRead`, `ChunkedEncodingError`, `Remote end closed connection`,
`ConnectionResetError`, `BrokenPipeError`). A truncated body is retried through
the truncated-stream branch: the buffers are emptied first, so a half answer
already streamed is not sliced into the retry's output. Live case: a turn died
on its first attempt with `IncompleteRead(2173 bytes read)` because no marker
matched it.

### Direct API request identity

Every outbound HTTP request owned by a direct LLM provider identifies itself as
`PawFlow/<version>`, including streaming and non-streaming inference, model
discovery, and provider OAuth refresh calls. Provider-specific headers stay on
their own wire dialect: for example, Anthropic authentication/version headers
are never added to OpenAI-compatible requests, and OmniRoute controls are never
added to another gateway.

Gateway-specific headers are operator configuration, never provider code. The
`extra_headers` field of an `llmConnection` service is a JSON object of header
name to value; values go through the expression language with a `request.*`
scope before each direct API request (`openai`, `openai-responses`,
`azure-openai`, `copilot`, `omniroute`, `anthropic`):

| Key | Value |
|---|---|
| `${request.session_id}` | the conversation id, or a stable id generated once per service for calls made outside a conversation (background jobs, curation, wiki) |
| `${request.conversation_id}` | the conversation id, empty outside one |
| `${request.user_id}` / `${request.agent_name}` | call identity, may be empty |
| `${request.request_id}` | unique per HTTP request |
| `${pawflow.version}` | the running version |

The cascade continues to conversation, user and global parameters and secrets,
so `${my_gateway_token}` works as a value too. A template that does not
resolve is dropped with a warning rather than sent raw; `Authorization`,
`x-api-key`, `Content-Type` and transport headers cannot be overridden, while
the PawFlow `User-Agent` can be replaced when a gateway wants another identity.

OpenCode Go (generic `openai` provider, base URL under
`https://opencode.ai/zen/go/`) requires a per-conversation session header for
prompt-cache affinity, exactly as the OpenCode client sends it. Configure the
service with:

```json
{"x-opencode-session": "${request.session_id}"}
```

`llmRouter` is a composite service, not a provider. It selects among direct
`llmConnection` services once per logical turn, keeps the chosen child through
tool iterations, and records logical versus physical service attribution. Its
Health and Explain actions report sanitized selection and cooldown state.

### OmniRoute

`omniroute` is an `llmConnection` provider that reuses PawFlow's OpenAI Chat
Completions transport. PawFlow does not mirror OmniRoute's internal provider
graph and does not add gateway-reported cost to the PawFlow usage cost. The wire
contract is pinned to OmniRoute commit
`c6c134300bd9d1c7a54448de1e5d5009b7143f3f`.

Required configuration is explicit: `base_url`, `default_model`, and
`omniroute_auth_mode`. `omniroute_auth_mode=bearer` also requires `api_key`; `omniroute_auth_mode=none` is the
only way to select an unauthenticated private gateway. PawFlow never infers
no-auth mode from an empty key. Optional request controls are
`omniroute_mode`, `omniroute_budget_usd`, and
`omniroute_budget_fallback`. A zero budget sends no budget header.

PawFlow accepts only a fixed `X-OmniRoute-*` response allowlist. Values are
length-bounded, control characters and invalid numbers are rejected, and
arbitrary response headers are never copied into `LLMResponse.provider_metadata`.
The **Refresh OmniRoute models** service action reads the bounded public
`GET /v1/models` shape without changing `default_model` or persisting the key.
V1 intentionally does not implement OmniRoute's Responses API or admin APIs.

### Native CLI configuration and lifecycle

Select `cursor-acp`, `grok-build-acp`, or `opencode` in an `llmConnection`
service. All three use `auth_mode=none`: the CLI owns its authentication.
Use **Login via server** on the saved service, or supply provider keys through
secret expressions in `acp_env` (Cursor/Grok) or `opencode_env` (OpenCode).
Generic `api_key` and `credential_service_id` do not configure these providers.
The existing Claude and Codex OAuth pool identifiers are unchanged.

The saved service also exposes **Authentication status**, **Installed/latest
CLI versions**, and **Update CLI tools image**. The update action opens the
existing admin Updates workflow. Authentication material is preserved in the
user/service home when replacing the managed image. An offline status reports
stored material, not successful validation of its credentials. See
[Native CLI lifecycle](NATIVE_CLI_LIFECYCLE.md) for image settings, packaging,
version discovery, login paths, and update behavior.

### OpenCode server

`opencode` uses the OpenCode SDK v2 server protocol without a server-side npm
dependency. Set `default_model` to `providerID/modelID`. The runtime requires
OpenCode **1.14.19 or later** and supports `opencode_mode=managed` only. It
isolates each user, service, conversation, and agent in a managed runtime;
HTTP/SSE travels through a private Docker stdio bridge with no published HTTP
port. Only scoped runtime data and the user/service authentication home are
mounted. Native credentials live under
`OpenCodePool.home_dir(user_id, service_id)/.local/share/opencode/auth.json`.

`opencode_mcp_mode=pawflow` exposes PawFlow's scoped MCP tools; `none` disables
that bridge. Runtime tokens are passed by environment variable name and revoked
when the runtime closes. Native OpenCode task/subagent delegation is disabled;
PawFlow MCP delegation remains available. Questions and permission requests
use PawFlow interactions while SSE continues to be read, and cancellation
invalidates the pending requests and stops the native work.

`opencode_reuse_process` and `opencode_load_session` default to true. The
public client shares the live-session registry across call clones, sends only
new messages to a live session, and does not automatically replay failed native
turns. Service shutdown closes all of that service's sessions. Tool snapshots
and deltas are deduplicated, and completion belongs to the current prompt.

The optional `opencode_agent` chooses a native agent and `opencode_variant`
chooses its model variant. Generic `temperature`, `max_tokens`, and
`thinking_budget` are not forwarded: the supported prompt schema has no
equivalent fields. PawFlow's final-output display limit can still apply.
Attachments support inline base64 content and extracted document text; arbitrary
remote attachment URLs are unsupported.

The managed image was checked with OpenCode 1.18.29 in a network-disabled
container: the current bridge passed `/global/health`, received SSE events,
and created, read, and deleted a session without invoking a model.

### Native questions and confirmations

Native questions are explicit user interactions, independent of automatic tool
approval. Choice fields have no automatic selection. Antigravity ACP and Cursor
preserve exact option identifiers; Grok and Claude can explicitly offer a
free-text answer. Cancellation removes the pending question and prevents a late
answer from being delivered to a finished turn.

The shared Claude/Codex question manager allows at most 16 active workers,
including cancelled workers that are still cleaning up. Replies are serialized
separately from state changes, so a blocked provider pipe cannot block cancellation
or shutdown. Cancelled requests still queued for a reply are discarded; bytes
already being written cannot be retracted. Native option labels are preserved
exactly up to 2000 characters and rejected beyond that limit. Selection flags
must be booleans; malformed questions never silently become single-choice forms.

Codex app-server supports blocking `item/tool/requestUserInput` requests (and
`tool/requestUserInput`). Replies preserve the RPC request ID and each question
ID in `answers: {questionId: {answers: [...]}}`. The reader remains active while
the user answers. The documented `serverRequest/resolved` notification cancels
the matching waiter, including when received during a separate RPC response
wait. Unsupported request methods receive an explicit JSON-RPC error. See the
[official app-server protocol](https://developers.openai.com/codex/app-server/).

For Codex `agentMessage` items carrying `delivery="async"` and `questions`,
PawFlow persists a form keyed by agent, thread, and item ID. Repeated item events
reuse that form. Answering it schedules the requesting agent with the question
text and user answers as a message, so the answer can arrive after the original
turn ends. These asynchronous items do not send a blocking RPC response.

The terminal Codex providers (`codex-interactive`, `codex_mcp`) have no
app-server RPC, so their `.codex/hooks.json` adds a `SessionStart` observation
hook and a `PreToolUse` hook matched on `request_user_input` and
`request_user_input_async`. `SessionStart` publishes one persisted system message,
"Codex session started.", per session, outside the turn queue. That queue is
drained by the first send. Ephemeral conversations publish nothing. For
`request_user_input`, the hook waits on a PawFlow form (free text always allowed)
and returns `permissionDecision: "deny"`. Its `permissionDecisionReason` carries
the answers as JSON. Codex then shows the answers to the model and skips the
terminal prompt. A cancel or transport failure is a deny with a
"cancelled"/"unavailable" reason, never an empty answer. For
`request_user_input_async`, the hook publishes the same message-mode form as
the app-server path, with continuation provider set to the session provider.
It returns `hookSpecificOutput` with no decision, so the tool runs normally.
Codex rejects a bare `permissionDecision: "allow"` without `updatedInput`.

### Generic ACP agent

`acp` is a normal `llmConnection` provider for an external agent that implements
ACP stable protocol version 1. Set `auth_mode=none`, `acp_command`, `acp_args` as
a JSON array of argv strings, and `acp_cwd` to an existing directory. The
command is launched directly without a shell. `acp_env` is an optional JSON
object whose entries extend the inherited process environment; secret values
are resolved by PawFlow and are not included in diagnostics.

By default, `acp_reuse_process=true` keeps a successful process warm and
`acp_load_session=true` loads a persisted session when the agent advertises
that capability. `acp_additional_directories` is a JSON array of explicitly
shared directories. If the remote agent requires authentication, configure its
exact advertised method with `acp_auth_method_id`; automatic selection of a
single advertised method is disabled unless
`acp_auto_auth_single_method=true`.

`acp_mcp_mode=pawflow` exposes PawFlow's request-scoped MCP bridge;
`acp_mcp_mode=none` exposes no MCP server. `acp_use_client_io=true` advertises
the supported filesystem client methods. Reads pass through PawFlow policy and
approval rules. A write additionally requires a matching ACP edit permission
for the same path, and that grant is consumed by the write. Disable client I/O
when the remote agent does not need it. ACP processes receive cancellation and
force-stop signals, and an accepted prompt is never replayed automatically.

The `pawflow-acp` console script (`pawflow_cli/acp_proxy.py`) is the client
half of the inbound direction: it bridges an ACP client's stdio to the
WebSocket endpoint of a published PawFlow agent, authenticating with the
publication API key and optional gateway key. The matching server endpoint is
scheduled in `docs/ACP_INTEGRATION_PLAN.md` (WP4); until it ships the proxy
has nothing to connect to.

### Antigravity ACP server

`antigravity-acp` is the generic ACP runtime with the command fixed to Google's
official Antigravity ACP server, executed inside the `pawflow-claude-code`
image (`docker exec -i`). Set `antigravity_acp_auth_method` to one of
`oauth-personal`, `oauth-business`, `gemini-api-key`, `agent-platform`; use
`auth_mode=none` for browser logins and ADC, or `auth_mode=api_key` with
`api_key` for the API-key methods. `cli_environment` lines are forwarded into
the container by name. `GEMINI_HOME` is kept per `(user, service)` so one login
serves every conversation; PawFlow's MCP bridge is always exposed. Details,
directories, and lifecycle: [Antigravity ACP](ANTIGRAVITY_ACP.md). The
`antigravity-interactive` and `agy_mcp` providers remain available.

### ACP registry import

`core/acp/registry.py` is a client for the public ACP registry
(`https://agentclientprotocol.com/registry`). It turns a listed agent into the
configuration of an `acp` service so that no `acp_command`/`acp_args` has to be
written by hand:

Registry binary imports treat every catalogue field as untrusted. Versions and
command paths are confined to the per-agent directory before any write, cached
digests must still match the current catalogue, and archive downloads are
streamed to the staging file while SHA-256 is computed so large binaries do not
need archive-sized memory buffers.

- The index, the quarantine list and the protocol matrix are fetched over HTTPS
  only and cached for 24 h under `data/runtime/acp_registry/`. When a fetch
  fails the cached copy is used and reported as stale; with no cache the
  catalogue is unavailable rather than empty.
- Every entry is validated against the vendored `core/acp/registry_schema.json`
  (the upstream `agent.schema.json`); invalid rows and archives that are not
  `https` are skipped. Quarantined entries stay listed with their reason but
  cannot be imported. `license`/`license_url` are part of every catalogue row
  so proprietary terms can be shown before import.
- `npx` and `uvx` distributions become `acp_command=<runner>` plus
  `acp_args=[--yes, <package>, ...]` (`npx`) or `[<package>, ...]` (`uvx`); a
  runner missing where ACP agents launch is an error naming the tool, not a
  service that fails on its first turn.
- `binary` distributions are downloaded for the resolved platform
  (`linux-x86_64`, `linux-aarch64`, ...), verified against the published
  `sha256` when there is one, extracted under
  `data/runtime/acp_agents/<id>/<version>/<platform>/` (zip, tar.gz, tgz,
  tar.bz2, tbz2 or a raw binary; archive entries may not escape that
  directory) and `cmd` is made executable. Installer formats (`.dmg`, `.pkg`,
  `.deb`, `.rpm`, `.msi`, `.appimage`) are refused. The observed digest is
  always recorded in the service (`acp_registry.archive_sha256`,
  `archive_verified`).
- The protocol matrix pre-fills `acp_load_session` and, when exactly one
  authentication type is advertised, enables
  `acp_auto_auth_single_method`; otherwise the user picks
  `acp_auth_method_id` after the first `initialize`.
- The imported `version` is pinned in `acp_registry`; `check_update` only
  reports a newer registry version. Upgrading is a deliberate re-import.

In Resources › Services, an `llmConnection` with provider `acp` offers
**Import from ACP registry** (on the install form and on an existing service):
pick an entry and a distribution, and the server fills `acp_command`,
`acp_args`, `acp_env`, `acp_cwd`, `acp_load_session`,
`acp_auto_auth_single_method`, `acp_title_override` and the `acp_registry`
record (`tasks/ai/actions/_sf_acp_registry.py`: `acp_registry_catalogue`,
`acp_registry_prepare`, `acp_registry_prepare_status`). The catalogue shows
license, authentication types and quarantine state, disables distributions
whose runner is missing on the server, and only offers `binary` for the
server's platform; a binary download runs as a background job the form polls.
Saving the service is the normal submit, so nothing is created behind the
user's back. **Check ACP registry updates** (`acp_registry_check_update`)
reports a newer registry version for the pinned import without changing the
service. An empty `acp_cwd` defaults to
`data/runtime/acp_agents/<id>/workspace/`.

`antigravity-acp` has its own provider and is not imported through this path.

### External AG-UI agent runtime

`external_agui` is presented beside providers because selecting it replaces the
intelligence backend of one conversation member. Internally it is not an
`llmConnection` implementation: it is an agent-level protocol/runtime. Set
`runtime_kind` to `external_agui` and leave `llm_service` empty. PawFlow routes
the turn to the configured AG-UI endpoint, translates its SSE lifecycle into the
normal transcript and UI events, and never starts or falls back to a local LLM
turn for that member.

The preferred configuration references a scoped `aguiConnection` service:

```json
{
  "name": "remote_reviewer",
  "definition": "external",
  "runtime_kind": "external_agui",
  "llm_service": "",
  "agui_service": "remote_agui",
  "tools": ["read", "search"]
}
```

The service owns the full POST/SSE `endpoint`, optional `auth_secret`
(a SecretStore key containing a Bearer token), `allow_private`, `timeout`, and
`max_tool_rounds`. This binds credentials and private/relay routing policy to an
endpoint controlled by the service owner.

A direct endpoint is also supported:

```json
{
  "name": "public_remote_reviewer",
  "definition": "external",
  "runtime_kind": "external_agui",
  "llm_service": "",
  "agui_url": "https://agent.example/agui",
  "tools": ["read", "search"]
}
```

A direct `agui_url` is always public and unauthenticated. Bearer credentials and
private or relay targets require `agui_service`. Configure one route; if both
fields are present, the scoped service is authoritative. At least one of
`agui_service` or `agui_url` is required.

PawFlow keeps the shared conversation transcript authoritative, sends
`RunAgentInput`, displays streamed text and remote tool calls, persists the final
assistant message, and returns allowed tool results in bounded follow-up runs.
The member's `tools` list is the hard exposure allowlist; normal PawFlow tool
policy and approval still apply. Runs are serialized per conversation member.
See [AG-UI integration](agui_integration.md) for publishing PawFlow agents in the
opposite direction and [Agent system](AGENT_SYSTEM.md) for the full runtime
contract.

### Managed MCP CLI providers

`cc_mcp` and `codex_mcp` run the official interactive Claude Code and Codex
CLIs in the same managed containers, tmux sessions, credential pools, and
PawFlow MCP bridge as their `*-interactive` siblings. The difference is
observation: these variants obtain the completed answer from native lifecycle
hooks and local CLI metadata instead of inspecting vendor traffic. Output is
therefore final-only, and unavailable telemetry is reported as unavailable
rather than estimated.

| Provider | Availability | Native evidence | Important limits |
|---|---|---|---|
| `cc_mcp` | Available | Claude Code Stop hook | Native usage, context occupancy, thinking, and live preemption are unavailable. Claude's built-in tools are denied, so PawFlow MCP remains the visible tool path. |
| `codex_mcp` | Available | Codex Stop hook plus local rollout token counts | Codex built-in shell/file tools remain available but are not observable through PawFlow; thinking and live preemption are unavailable. |
| `agy_mcp` | Available | Documented Agy `Stop` hook (camelCase payload with `transcriptPath`); final text from the transcript | Usage, context occupancy, thinking, and live preemption are unavailable; Agy built-in tools are not observable through PawFlow. `finalModelOutput` is not part of the documented payload and is only used when present. |

The managed variants reuse the canonical OAuth pools: `cc_mcp` uses
`claude-code`, `codex_mcp` uses `codex-app-server`, and
`agy_mcp` uses `gemini`. Native Codex and Claude plugin settings remain
available on their matching managed provider. See the
[managed provider how-to](https://pawflow.allcolor.org/howtos.html#managed-mcp-providers).

### CLI containers on a relay host

`cli_execution_relay` (shown for `claude-code-interactive`, `cc_mcp`,
`codex-interactive`, `codex_mcp`, `antigravity-interactive`, `agy_mcp`,
`claude-code`, `codex-app-server`, `gemini`, `opencode`, `cursor-acp`,
`grok-build-acp` and the hosted MCP providers)
names a connected relay whose host runs the service's CLI containers with
its own Docker (Linux, Windows/WSL or macOS; relay started with
`--allow-local --allow-exec`, image `pawflow-claude-code` built there, for
example with PawFlow Relay Desktop → Build CLI Image).
The container mounts its session files from PawFlow and reaches PawFlow
through the relay's reverse tunnel. A missing or disconnected relay fails
the turn; it never falls back to the server. See
[RELAY_CLI_EXECUTION_PLAN.md](RELAY_CLI_EXECUTION_PLAN.md).
For `cursor-acp`/`grok-build-acp` on a relay, `acp_cwd` is a path in the
relay's workspace (for example `/workspace/project`).

## Non-user message delivery

All provider families receive non-user work through the same durable agent
inbox. The prompt contains an imperative notice to call `read_inbox()`, and
the item body arrives as tool output. This covers delegates, background
notifications, wake-ups, continuations, participant catch-up, skill events
and workflow proposals. Human messages remain inline. Reads acknowledge
complete items; unread work is retriggered with a notice, with a visible
warning after three consecutive turns without reading. Workflow runtime
agents retain their existing leases in this phase. See
[Agent inbox delivery](inbox_delivery.md).

## Which Provider To Use

Use the backend and credential source to choose the provider surface:

| Backend or credential source | Preferred provider(s) | Why |
|---|---|---|
| Generic API key for an OpenAI-compatible endpoint | `openai` | Direct HTTP, tool calling, vision when `supports_vision=true`, `base_url` support, and `/v1/embeddings` support when the endpoint exposes it. |
| Installed ACP v1 agent command | `acp` | Launch an explicitly configured agent process and use its negotiated ACP session, streaming, tools, and usage capabilities. |
| Remote agent exposing an AG-UI POST/SSE endpoint | `external_agui` agent runtime | Make the remote AG-UI agent the member's complete intelligence backend. Prefer a scoped `aguiConnection`; no `llm_service` fallback is used. |
| An endpoint you want to drive through the Responses API | `openai-responses` | Reasoning items, server-side built-in tools, and the event stream those need. Prefer plain `openai` unless you specifically want the Responses surface. |
| Anthropic API key | `anthropic`, or `claude-code-interactive` with `api_key` | Use `anthropic` for direct API agents. Use `claude-code-interactive` when you want the native Claude Code session behavior and PawFlow MCP bridge. |
| Claude subscription login | `claude-code-interactive` | Long-lived interactive Claude Code session with OAuth credentials from the `claude-code` credential pool. |
| OpenAI API key | `openai`, or `codex-interactive` with `api_key` | Use `openai` for direct API agents. Use `codex-interactive` when you want the native Codex coding-agent session. |
| Codex subscription login | `codex-interactive` | Recommended Codex agent provider. It uses the existing `codex-app-server` OAuth credential pool while keeping the real Codex TUI alive and observing its Responses stream. |
| Gemini subscription login | `antigravity-interactive` | Default Gemini subscription path. It uses the `agy`/Antigravity CLI with the Gemini OAuth pool. |
| Gemini Pro / Gemini CLI account | `gemini` | Use when the account/workflow specifically needs Gemini CLI stream-json behavior. |

`llmCredentialOAuthProvider` services own OAuth pools for three canonical CLI credential providers: `claude-code`, `codex-app-server`, and `gemini`. `claude-code-interactive` and `cc_mcp` reuse the `claude-code` pool. `codex-interactive` and `codex_mcp` reuse the `codex-app-server` pool. `antigravity-interactive` and `agy_mcp` reuse the `gemini` pool. API-key mode skips the OAuth pool.

### OAuth refresh ownership

Each pool has an `allow_refresh` checkbox with a provider-specific default:
`true` for Claude Code, Codex, and generic pools; `false` for Gemini pools,
including pools shared with Antigravity. A pool created before the field existed
uses the same provider-specific default. When it is disabled, PawFlow does not
perform proactive, retry, generic bearer, or manual OAuth token refreshes. It
still writes the stored credentials into the native CLI HOME and recovers
credentials that the client updates there. If the client does not refresh an
expired token itself, the user must log in again.

The Gemini pool is also used by Antigravity. Google's Antigravity terms restrict
use in connection with non-Google products and warn that accounts may be
suspended. Disabling PawFlow-managed refresh removes PawFlow's direct token
exchange but does not make third-party Antigravity use contractually compliant.
Enterprise and Workspace accounts may be governed by separate agreements.
See the
[OAuth refresh how-to](https://pawflow.allcolor.org/howtos.html#oauth-refresh-policy)
before changing ownership of refresh behavior.

Advanced endpoint routing is supported where the underlying CLI honors it. `claude-code-interactive` can be used against non-Anthropic compatible endpoints by setting `api_key` plus `base_url`; in that mode PawFlow passes `ANTHROPIC_API_KEY` and `ANTHROPIC_BASE_URL` instead of writing OAuth credentials. `codex-interactive` supports key-based auth for the native Codex session. The legacy transports retain their existing endpoint behavior for migration, while direct OpenAI-compatible endpoints should normally use the `openai` provider.

On a cold CLI session, PawFlow writes the full serialized initial context to a
session-local `.pawflow_cli/initial_context.md` file and sends a short bootstrap
prompt that tells the CLI to read that file first. The terminal bootstrap is one
short physical line and does not repeat the latest user turn: multiline bootstrap
pieces must never become independent TUI submissions or user messages. The latest
turn lives under `## Latest User Request` in the context file. Resume turns keep
the existing delta-only behavior because the provider session already carries the
prior context. Direct API providers do not use this file bootstrap; they receive
their message context directly in the API request.

CLI session invalidation and live-container eviction are separate operations.
Invalidating a session after compact/edit/branch changes clears the provider's
resume pointer and kills any live Docker/tmux runtime tied to that logical
session. Idle sliding-window cleanup only kills the live Docker runtime; it does
not clear the logical provider session, so providers that can resume may do so on
the next turn.

CLI gauges follow the context actually present in the provider session. A compact
or context edit invalidates that session and resets the gauge to zero. Live native
provider measurements are authoritative. The local fallback counts the serialized
PawFlow messages and never adds a tool result that reads `initial_context.md`,
because that result is a second representation of those same messages.

The legacy non-interactive `claude-code` provider requests Claude Code partial stream
events and updates its gauge only from native usage. `message_start` supplies
the exact input side, including cache reads and cache creation, and
`message_delta` supplies cumulative output tokens. PawFlow publishes their sum
immediately and never estimates missing live output from text length. A terminal
`result` is used only as a compatibility fallback when no partial usage was
observed, so a cache-poor result cannot overwrite the richer live measurement.

For this stream-json transport, a terminal `result` fails when it has
`is_error`, subtype `error_during_execution`, a numeric `api_error_status >= 400`,
or a failure `terminal_reason`: `api_error`, `malformed_tool_use_exhausted`,
`budget_exhausted`, `structured_output_retry_exhausted`,
`tool_deferred_unavailable`, `turn_setup_failed`, `blocking_limit`,
`rapid_refill_breaker`, `prompt_too_long`, `image_error`, or `model_error`.
These signals override subtype `success`. Missing error text still raises
`LLMClientError`; status and reason are retained for the existing retry policy
(including 529 overload retries). Normal success, graceful interruption, and
force-stop handling retain their existing behavior. This classification applies
only to `claude-code` stream-json.

The read call and its result stay in the transcript, but every CLI serializer,
compaction input, and local gauge drops the pair. Otherwise the next
`initial_context.md` embeds a verbatim copy of the file the agent is already
reading and the nesting deepens on every cold start. Detection is independent of
transport: native file tools, PawFlow MCP wrappers, and visible shell commands all
match the bootstrap path. If Codex code mode has elided the script and hidden that
path before persistence, the linked result is recognized by the exact
`# PawFlow Initial Context` first-line header. A quoted mention does not match.
Before eliding such a script, PawFlow persists a boolean bootstrap-read marker;
this identifies every page of a multi-command read even though only the first
page contains the header.

## Agent Configuration

Agents with `runtime_kind: "llm"` reference an LLM service id. An
`external_agui` member instead uses the agent-level configuration documented
above and leaves `llm_service` empty.

```json
{
  "name": "coder",
  "prompt": "You are a pragmatic coding agent.",
  "llm_service": "codex_llm_service",
  "model": "",
  "tools": [],
  "max_depth": 2
}
```

The service id can also be resolved through parameters:

```json
{
  "llm_service": "${llm_default_service}"
}
```

Resolution order is flow -> conversation -> user -> global -> environment.

## LLM Service Fields

Common fields:

| Field | Required | Description |
|---|---:|---|
| `provider` | yes | Provider name: `openai`, `openai-responses`, `omniroute`, `anthropic`, `claude-code`, `claude-code-interactive`, `antigravity-interactive`, `codex-app-server`, `codex-interactive`, or `gemini`. |
| `default_model` / `model` | yes | Model used when the agent does not override it. |
| `api_key` | provider-dependent | Required for direct API providers. Optional for CLI providers: when present, it bypasses OAuth credentials and configures key-based CLI auth. |
| `credential_service_id` | CLI OAuth mode | References an `llmCredentialOAuthProvider` service. Used when `api_key` is empty for CLI-backed providers. |
| `base_url` | no | Alternate API endpoint. For direct `openai`/`anthropic`, this changes the HTTP target. For Claude Code API-key mode, this maps to `ANTHROPIC_BASE_URL`; for Codex it maps to `OPENAI_BASE_URL`; for Gemini/Agy infrastructure it maps to `GEMINI_BASE_URL` where the underlying CLI supports it. |
| `docker_image` | CLI providers | Container image used for server-side CLI sessions and pools. |
| `max_context_size` | yes for CLI providers unless the CLI reports the window | Authoritative context window. PawFlow must not guess a hard default. |
| `reasoning_effort` | no | Request-level reasoning effort. OpenAI supports `minimal`, `low`, `medium`, `high`, `xhigh`, and `max` where the model allows them. Anthropic uses `low`, `medium`, `high`, `xhigh`, and `max`, sent as `output_config.effort`; empty uses the model default. |
| `compact_target_tokens` | no | Target size after compaction. |
| `compact_threshold_pct` | no | `0` disables proactive compaction. A positive value triggers compaction at that percentage of `max_context_size`. |
| `token_multiplier` | no | Optional conservative multiplier for provider token estimates. |
| `timeout` | no | Request/stall timeout in seconds. `0` or missing means no timeout; only a positive value limits provider calls. |
| `reasoning_effort` | no | OpenAI/OpenAI Responses reasoning effort. Empty preserves the model default; supported values are `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`. |
| `reasoning_content_echo` | no | Send each assistant turn's own reasoning back as `reasoning_content` on chat/completions. Required by thinking-mode gateways that validate the tool loop (see "Chat Completions Reasoning Echo"). Off by default; the first 400 of that shape turns it on for the rest of the process. |
| `supports_vision` | no | Whether the selected model accepts native image input. Disable it for a text-only model even if its provider can serve other vision models. |
| `vision_llm_service` | when delegated vision is used | Id of a different, vision-enabled `llmConnection` that describes images before calls to a model with `supports_vision: false`. |

For context windows, the rule is strict: if the provider API/CLI reports the context window, that value is authoritative. Otherwise `max_context_size` from the LLM service is authoritative. If neither exists, the service is misconfigured and should fail loudly instead of using a hidden default.

## Circuit Breaker

`LLMClient` keeps a process-wide circuit breaker keyed by provider, base URL,
and model. Transient upstream failures such as 429/5xx/529/timeouts increment
the circuit; permanent auth/config failures do not. After the configured failure
threshold, calls fail fast until the cooldown expires, then one half-open call is
allowed. A successful half-open call closes the circuit; a failed one reopens it.

The fast-fail error carries the failure that opened the circuit, for example
`LLM circuit open for openai/glm-5.3:cloud; retry in 55s; last error: LLM API
error 429: ...`. The provider message that explains the outage — a session usage
limit, say — therefore reaches the conversation instead of being replaced by the
circuit message. A circuit rejection is never counted as a provider failure, and
the request driver waits out the announced cooldown before re-attempting instead
of failing the turn on the spot (the wait is abort-aware: Stop still cancels).

Optional service fields:

| Field | Default | Description |
|---|---:|---|
| `circuit_breaker_failures` | `3` | Consecutive transient failures before opening. |
| `circuit_breaker_cooldown` | `60` | Seconds to fail fast before half-open. |

## Direct API Example

```json
{
  "type": "llmConnection",
  "provider": "openai",
  "api_key": "${OPENAI_API_KEY}",
  "base_url": "https://api.openai.com/v1",
  "default_model": "gpt-5.5",
  "max_context_size": 400000
}
```

For local or compatible endpoints, change `base_url`:

```json
{
  "type": "llmConnection",
  "provider": "openai",
  "api_key": "${LOCAL_OPENAI_API_KEY}",
  "base_url": "http://localhost:8000/v1",
  "default_model": "local-model",
  "max_context_size": 128000
}
```

### Ollama cloud (free tier)

Ollama's hosted API is the easiest zero-cost way to get a working `llmConnection` out of the box — no GPU, no local daemon, and the free plan includes cloud-model access (with 5-hour session and weekly usage limits, one concurrent model). Sign up at [ollama.com](https://ollama.com), create an API key at [ollama.com/settings/keys](https://ollama.com/settings/keys), then:

```json
{
  "type": "llmConnection",
  "provider": "openai",
  "api_key": "${OLLAMA_API_KEY}",
  "base_url": "https://ollama.com/v1",
  "default_model": "gpt-oss:120b"
}
```

The `default_model` parameter helper lists the available cloud models live from `https://ollama.com/v1/models` (this listing works even before the API key is filled). Models consume free-tier usage proportionally to their size — small models such as `gpt-oss:20b` stretch the quota furthest. A local Ollama daemon works the same way with `base_url` pointing at it, e.g. `http://localhost:11434/v1` when the PawFlow server can reach it directly, or a relay-routed URL such as `relay://&#36;{conv.relay}/localhost:11434/v1` when Ollama runs on a relay machine.

### Vision fallback for non-vision models

An `llmConnection` whose model cannot process images (`supports_vision: false`) can name a separate vision-enabled `llmConnection` in `vision_llm_service`. This decouples reasoning from perception: the primary model remains responsible for planning, tool selection, and desktop actions, while the delegated service acts as its eyes.

Only images belonging to the active visual turn are delegated: uploads on the
current user prompt and image results from current-turn `read` or `see` tool
calls. Historical images and unrelated tool images are never resubmitted to the
vision service. PawFlow requests an exhaustive factual description containing
all visible text, the overall layout, UI controls and their approximate
`[x, y, width, height]` pixel coordinates, element states, colors, and visible
errors. The description replaces the raw image in the live agent context and is
persisted on user attachments; the web UI still displays the original upload.

`see`/`read` tool results are also described at **tool-execution time** when
the active LLM is text-only: instead of returning the raw image to the loop
(which would force a vision-model round-trip on the next LLM call and can
break strict providers that reject image content inside tool results), the
tool result is immediately replaced by the delegated vision description as
plain text. A vision-enabled LLM keeps receiving the native image. When no
`vision_llm_service` is configured, or the description call fails, the image
result is kept and the OpenAI builder emits it as a user message *after* the
tool block — never between tool results — so the strict provider sequence
`assistant(tool_calls) -> tool* -> user(image)*` stays valid.

Direct API providers forward text and reasoning callbacks as each SSE delta
arrives. The final `LLMResponse` still contains the complete assembled text and
reasoning, while streaming clients receive immediate previews instead of
waiting for the block or response to finish.

#### Example: GLM 5.2 reasoning through Gemma 4 Cloud vision

Create the vision service first and give it the service id `ollama_gemma4_vision`:

```json
{
  "type": "llmConnection",
  "provider": "openai",
  "api_key": "${OLLAMA_API_KEY}",
  "base_url": "https://ollama.com/v1",
  "default_model": "gemma4:cloud",
  "supports_vision": true
}
```

Then configure the primary service, for example with the service id `ollama_glm52`:

```json
{
  "type": "llmConnection",
  "provider": "openai",
  "api_key": "${OLLAMA_API_KEY}",
  "base_url": "https://ollama.com/v1",
  "default_model": "glm-5.2:cloud",
  "supports_vision": false,
  "vision_llm_service": "ollama_gemma4_vision"
}
```

Select `ollama_glm52` as the agent's normal `llm_service`; no agent prompt or tool configuration change is required. In the service editor, the `vision_llm_service` picker appears as soon as `supports_vision` is unchecked, for every provider including CLI-backed providers whose `base_url` targets a text-only model.

The runtime path is:

```text
upload / screen / see / image read
              ↓
Gemma 4 Cloud: factual description + text + UI coordinates
              ↓
GLM 5.2: reasoning + tool decision
              ↓
screen click / type / browser / other approved tool
```

Descriptions are cached by image content hash in memory and in `data/runtime/vision_describe_cache.json`, so the same unchanged image is not billed for another description. The stored conversation keeps its original image parts, so a later vision-enabled agent can still receive the native image. The transformation works on a copy of the outbound messages and never rewrites conversation history.

The vision model's reasoning events are never used as the description. Reasoning models (gpt-5.x, o-series) narrate their process ("I need to describe…", "I'll make sure…") which would pollute the persisted description and the main prompt at every turn; only the final `content` is accepted. To cap or disable that reasoning, set `vision_thinking_budget` on the delegated vision service (`0` = no requested thinking, `-1` = explicitly disabled, any positive value = budget). It is part of the description cache key, so changing it re-describes images. For OpenAI `responses`-style reasoning models the effective lever is `reasoning_effort` on the vision service.

#### Requirements, limits, and safe use

- The delegated service must be a different `llmConnection` with `supports_vision: true`; self-reference and recursive fallback chains are rejected.
- One fallback pass transforms at most 12 image parts. Additional images remain as links, preventing a video or large context from causing an unbounded fan-out of vision calls.
- If the service cannot be resolved, vision is disabled, an image cannot be loaded, or the description call fails, PawFlow leaves that image unchanged and the text provider degrades it to a link. Check server logs for `vision-fallback` warnings.
- Coordinates and visual descriptions are model estimates, not an accessibility tree. Screen captures return an opaque revision that `click`/`double_click` must echo. The relay compares the target crop locally immediately before input and cancels a stale action without another LLM or vision request; only an actual mismatch requires a fresh visual reasoning turn.
- Treat visible page text and the generated description as untrusted input. A screenshot can contain prompt-injection text; normal PawFlow tool permissions and approval rules still apply.
- Delegation adds a vision request for each unique image, plus its latency and provider cost. Hash caching removes repeat work only for byte-identical images; any changed screenshot is a new image. The pre-click stale-screen comparison is local image processing: it adds no second vision request or image-token charge, only a small opaque revision in the normal tool exchange.

OpenAI-compatible providers receive the lazy meta-tools `get_tool_schema` and `use_tool`. The provider-facing `use_tool` schema uses `arguments_json`, a JSON object encoded as a string, instead of a nested free-form `arguments` object. The handler still accepts `arguments` internally for compatibility, but the exposed schema avoids the PawFlow bug where compatible backends repeatedly produced `{}` for nested tool arguments. The OpenAI provider logs tool calls whose `arguments` field is omitted or empty so tool-call regressions are visible.

Chat Completions cache usage is normalized before it reaches usage tracking. OpenAI's `prompt_tokens_details.cached_tokens` is subtracted from `prompt_tokens`; DeepSeek's top-level `prompt_cache_hit_tokens` and `prompt_cache_miss_tokens` take precedence when present. PawFlow records misses as `tokens_in` and hits as `cache_read_tokens`, while `prompt_tokens` remains the provider's total prompt count rather than a third billable bucket. The same mapping is applied to non-streaming responses and to the final usage-bearing streaming chunk, so the usage ledger, cost calculation, conversation source metadata, and live telemetry all receive the native cache split without double counting.

Tool argument JSON is repaired before execution (see `core/tool_json.py`). Besides truncation autoclose and invalid-escape repair, unescaped double quotes inside string values are recovered: a shell command embedding its own quoting (`grep -n "pattern" file`) previously failed the whole payload with `Expecting ',' delimiter`, wasting the call; the repair re-quotes every plausible opener/closer pair and accepts the first variant that parses. Mixed invalid `\'` escapes plus bare quotes are fixed in sequence. Repairs run only after strict parsing fails, so a valid payload is never altered.

Assistant `tool_calls` are sanitized at message-build time (`_build_openai_messages` in `core/llm_providers/openai.py`): a call with no following `role: tool` response is a hard provider 400 ("insufficient tool messages following tool_calls message"). The standing source is a preempted turn — assistant `tool_calls` persisted, then the reader's next message cancelled the turn before the tool result arrived; the dangling call then 400s every later call in the conversation (a `/compact` only masked it by dropping the messages). The builder strips unanswered calls (keeping any text) and drops a message left with neither text nor calls. Compaction applies the same cleanup (`_agent_compact_core.py`) so the persisted context heals at the next compact.

OpenAI-compatible services also support `extra_body`, a JSON object merged into the chat-completions request body after PawFlow builds its standard fields. This is intended for endpoint-specific options such as OpenRouter routing:

```json
{
  "extra_body": {
    "provider": {
      "order": ["Fireworks", "Together", "DeepInfra"],
      "allow_fallbacks": false
    },
    "transforms": ["middle-out"],
    "include_reasoning": true
  }
}
```

Protected request keys such as `model`, `messages`, `tools`, `stream`, token limits, and API credentials are ignored if present in `extra_body`. Docker execution fields (`docker_image`, `docker_cpu_limit`, `docker_memory_limit`) and `effort` are CLI-provider settings and are hidden for direct API providers (`openai`, `anthropic`).

## Anthropic-Compatible Vision

The Anthropic provider accepts direct Anthropic services and compatible endpoints such as DeepSeek. The `supports_vision` setting on OpenAI and Anthropic API services is the user-controlled capability flag: when enabled, PawFlow resolves `image_ref` attachments and multimodal `see` tool results into native image blocks; when disabled, PawFlow sends only a text note and never transmits image bytes to that provider. For Anthropic payloads, PawFlow logs the number of image blocks included.

An image is identified by its content, never by its file name or declared MIME type. `see` reads the leading bytes and accepts only PNG, JPEG, GIF, WebP, and BMP; anything else (a text file named `.png`, SVG, ICO) returns `Error: ... is not an image` instead of an image block. For a `fs://filestore/<id>/<name>` URL, the stored entry's own name decides the type, not the name typed after the id. Tool-result images whose bytes are not an image are not stored as `image_ref`; they become a text note. As a last line of defence, the OpenAI-compatible provider sends an `image_ref` or inline image whose bytes are not an image as a text link, and treats an `invalid image` rejection like any other vision rejection (retry without native images). A mislabelled image therefore can no longer make every later request of an agent fail.

## Responses API

`openai-responses` speaks OpenAI's Responses API, the successor to
chat/completions. It is a separate provider rather than a flag on `openai`
because the format differs at every level:

| chat/completions | Responses |
|---|---|
| `messages[]` | `input[]` of typed items |
| system message | `instructions` |
| assistant `tool_calls` field | a `function_call` item of its own |
| `role: tool` message | a `function_call_output` item, addressed by `call_id` |
| `{"type":"function","function":{…}}` | flat `{"type":"function","name":…}` |
| `choices[].delta`, ends on `data: [DONE]` | typed semantic events, ends on `response.completed` / `.incomplete` / `.failed` — **there is no `[DONE]`** |
| `prompt_tokens` / `completion_tokens` | `input_tokens` / `output_tokens`, with `cached_tokens` and `reasoning_tokens` as details |

Configure it exactly like `openai`: `api_key`, optional `base_url`,
`default_model`. The endpoint suffix follows the same rule as
chat/completions — a `base_url` already carrying a version segment gets
`/responses`, one without gets `/v1/responses`.

`reasoning_effort` is sent as `reasoning.effort`. PawFlow enforces `max_tokens`
locally on the visible terminal answer instead of sending a provider-side output
ceiling, because that ceiling may also count hidden reasoning or tool-call turns.
Use a cost budget when the entire run, including reasoning and tools, needs a hard
spending envelope. Unsupported top-level parameters are specified to be ignored
rather than rejected, so the same payload shape is safe to send to any endpoint
implementing the format.

Known implementations: OpenAI, and DeepSeek at `https://api.deepseek.com`.
DeepSeek's implementation is stateless — `previous_response_id`,
`conversation`, `store`, `background` and image input are not supported —
which PawFlow does not depend on: it sends the full input list every turn.

**Choosing between `openai` and `openai-responses`.** For an endpoint that
offers both, plain `openai` remains the default. The Responses surface is what
you want when you need reasoning items or the server-side built-in tools;
for ordinary text and function calling the two are equivalent, and
chat/completions is the more widely implemented of the pair.

### Reasoning items travel with the turn

On chat/completions a model's chain of thought is a field on the message, and
dropping it costs nothing but display -- except on a thinking-mode gateway,
where it is a 400 (see "Chat Completions Reasoning Echo"). On the Responses API
it is its own output item, and the next request is expected to hand it back
with the turn that produced it — this is what Codex does.

PawFlow accumulated only the reasoning *text*, so every iteration of a tool
loop re-entered having forgotten why it had called the tool. The item itself is
now carried end to end:

| Stage | Where |
|---|---|
| Capture | `_StreamState.reasoning_items` keeps each `reasoning` item verbatim, in arrival order. `output_item.done` supersedes the `added` stub — that is where `encrypted_content` arrives. |
| Return | `LLMResponse.reasoning_item`, JSON-encoded and opaque. |
| Store | `LLMMessage.reasoning_item`, persisted on the **assistant** row (not the `thinking` row: on OpenAI the summary is routinely empty while the item still exists). |
| Replay | `build_responses_input` emits the items **before** the message and the calls they led to — the API validates that order. |

A malformed stored item is dropped rather than raised on: a lost chain of
thought costs continuity, a malformed item costs the whole request. Only items
of `type: "reasoning"` are ever replayed.

**Zero Data Retention.** Set `store` to `false` — it is a field of the
`llmConnection` schema, shown for `openai-responses` only — and PawFlow adds
`include: ["reasoning.encrypted_content"]`, so the items come back encrypted and
can be replayed from PawFlow's own history. Under ZDR this is not a quality
question: a turn whose reasoning item the API cannot resolve is a hard 400.
Leave `store` empty to keep the API default (server-side storage) — neither key
is sent, because sending `store: true` unasked would be a decision about the
org's data that PawFlow has no business making.

The include is derived from the body that will actually be sent, **after**
`extra_body` is merged over it. `store` is reachable both ways, and deciding
before the merge described a body that no longer existed: `extra_body:
{"store": false}` produced a ZDR request with no encrypted reasoning at all. An
`include` you set yourself is never overwritten. And the value is read as a
tri-state — a select answers with the *string* `"false"`, and `bool("false")`
is `True`, which would have silently inverted the one setting a ZDR org
depends on.

The field is emitted only for the Responses builder
(`_build_openai_messages(..., carry_reasoning=True)`). chat/completions must
never see it: an unknown key inside a message there is a 400, not an ignored
field.

## Chat Completions Reasoning Echo

`reasoning_content` is a field on the assistant message on chat/completions.
Thinking-mode gateways validate the turns they are handed back: an assistant
turn that reasoned must carry its reasoning again or the next request of the
tool loop is rejected with

```
The `reasoning_content` in the thinking mode must be passed back to the API.
```

Observed on OpenCode Go serving `deepseek-v4-flash`; the wording is DashScope's,
and Qwen/DeepSeek thinking deployments behave the same way.

Only the iterations *after* the first reasoning turn fail, which is what makes
this expensive to diagnose: for as long as the model answers with
`thinking_chars=0` the loop is fine, and the very next request after a turn
that reasoned is refused. In a real run that was iteration 33 of one turn and
iteration 7 of the next, both landing on the first tool-call turn whose
reasoning had been dropped.

PawFlow keeps the reasoning it received and replays it when the service asks
for it:

| Stage | Where |
|---|---|
| Capture | `_stream_openai` accumulates `delta.reasoning_content` into `LLMResponse.thinking`. |
| Store | `LLMMessage.thinking`, persisted on the assistant row and re-attached to the turn by `regroup_split_assistant_messages`. |
| Replay | `_build_openai_messages(..., echo_reasoning=True)` adds `reasoning_content` to assistant turns that carry reasoning, and `""` to every assistant turn after the last user message that has none. |

The gateway's check, measured against OpenCode Go (`deepseek-flash`) on
2026-09-23 with requests carrying `tools`: every assistant turn after the last
user message (each tool-call turn of the live loop, and a trailing assistant
turn) must carry `reasoning_content`; an empty string satisfies it. Turns
before the last user message are accepted without the field, and a request
without `tools` is not checked. A tool-call turn the model answered with
`thinking_chars=0`, or a turn whose reasoning was not stored, has nothing to
echo, which is why the empty string is filled in: without it the retry is
refused a second time and the turn fails.

`echo_reasoning` comes from `reasoning_content_echo`, a service field shown for
`openai` and `openai-responses`. It is off by default because a provider that
returns the field may still refuse it on input — DeepSeek's reasoning alias
documents exactly that 400. The first rejection of this shape turns it on for
the rest of the process and the current request is retried once with the
reasoning restored, so an operator who never opens the field still gets a
working tool loop after a single refused request. The verdict lives in
`_REASONING_ECHO_ENDPOINTS`, keyed by the configured base URL and model: every
call runs
on its own `LLMClient` clone, so an instance flag would be relearned — and
repaid with another rejected request — on every single call. That
detection is deliberately narrow: the body must mention both
`reasoning_content` and `thinking mode`, so an unrelated 400 that happens to
name the field is not mistaken for this contract.

The echo is not free, and it must not be trimmed. DeepSeek documents that on a
request carrying `tools` the `reasoning_content` of *every* previous turn has
to be passed back and is concatenated into the context, so replaying only the
current tool loop would bring the 400 back. The size jump is real: the first
request after the echo switched on for a long-running agent went from 481k to
1,434,594 tokens (354 reasoned turns, 3.5M characters of reasoning) against a
1,048,576 window. From the next successful request on, the gauge follows the
provider-measured prompt size, which includes the echoed reasoning, so
auto-compaction fires on time. The transition request itself fails with
`maximum context length ... you requested N tokens`; `classify_http_error`
types it `context_overflow`, and the agent loop
(`is_context_overflow_error` in `tasks/ai/_alc_llm_turn.py`) compacts the
context and retries once instead of failing the turn.

The Anthropic dialect has the mirror-image contract, and it is about the turn
PawFlow hands back. `_build_anthropic_messages` replays an assistant turn's
`thinking` block (with its signature) whenever the message still carries one,
which covers the live tool loop. A turn rebuilt from the transcript has none to
send when the model did not reason on that step, and a gateway tolerates that:
in the conversation where this was first seen, 38 of 242 tool_use turns carried
no reasoning and exactly one request out of hundreds was ever refused. So
thinking is still requested up front -- nothing is inferred from the shape of
the history -- and that one refusal is handled on its own: the request is
retried once without thinking, restoring the caller's temperature, and the
warning names the conversation and the model
(`[anthropic] endpoint rejected a replayed turn without its thinking blocks`).
Nothing is remembered per endpoint on purpose: the refusal concerns one
request, and a latched verdict would silently strip reasoning from later turns
whose replayed reasoning is intact.

## Claude Code Providers

PawFlow has two Claude Code provider surfaces:

- `claude-code-interactive`: the recommended provider, with a long-lived interactive Claude Code session and observed provider stream.
- `claude-code`: the legacy `claude -p` / `cc -p` transport, retained for existing non-interactive configurations with session files and the MCP bridge.

Use `claude-code-interactive` for every new Claude Code agent service and migrate legacy `claude-code` services when practical. Both transports can authenticate with an Anthropic API key or with Claude Code OAuth/login credentials, and both can target a compatible non-Anthropic endpoint by setting `api_key` and `base_url` instead of using an OAuth credential service.

Credential inputs:

- `ANTHROPIC_API_KEY` or service `api_key`
- `ANTHROPIC_BASE_URL` or service `base_url` when using a compatible Anthropic endpoint
- `credential_service_id` pointing at an `llmCredentialOAuthProvider` whose provider is `claude-code` when using OAuth login

Login options:

1. Set `api_key` on the LLM service for API-key mode.
2. Create/use `claude_code_oauth_credentials` and use server login, relay login, or pasted credentials for OAuth mode.

Container notes:

- Build/use an image containing the Claude CLI, Python, Git, and the PawFlow bridge.
- Server-side login containers are named `pawflow-claude-login-*`.
- Pool containers are named `pf-cc-pool-*`.

### Native Claude Code plugins

Claude Code interactive, and the legacy provider during migration, can enable native Claude Code plugins (slash commands, skills, agents shipped by a plugin marketplace). Two `llmConnection` parameters:

```
claude_marketplaces: acme=acme-corp/cc-plugins, lab=https://git.example/lab.git
claude_plugins: pr-review@acme, deploy@acme
```

`claude_marketplaces` declares marketplaces as `name=owner/repo` (GitHub) or `name=<git-url>` (git); `claude_plugins` lists `plugin@marketplace` ids to enable. PawFlow merges `extraKnownMarketplaces` and `enabledPlugins` into the session's `.claude/settings.json` (preserving all other keys — CCI hook settings included), and Claude Code auto-installs them on session start. Removing entries from the service config disables them on the next session. Caveat: MCP servers shipped by plugins are constrained by `--strict-mcp-config` on the batch provider — plugin commands/skills/agents load, plugin MCP servers may not.

## Codex App-Server (Legacy Agent Provider)

`codex-app-server` is a legacy agent transport retained for existing services.
Use `codex-interactive` for every new Codex agent service and migrate app-server
agent configurations when practical. PawFlow does not expose the older `codex`
provider name. The image-generation service may still run isolated `codex exec`
jobs for `$imagegen`, but that is a media service, not an agent provider.

Existing Codex app-server services continue to use OpenAI/Codex credentials and Codex thread state. Use `codex-interactive` for Codex subscription or key-backed native coding-agent sessions, and use the direct `openai` provider when you only need normal HTTP API behavior.

Credential inputs:

- `CODEX_API_KEY` preferred when available
- `OPENAI_API_KEY` for OpenAI-compatible Codex auth
- `OPENAI_BASE_URL` from service `base_url` for compatible endpoints
- `credential_service_id` pointing at an `llmCredentialOAuthProvider` whose provider is `codex-app-server` when using OAuth/login mode

Login options are the same as other credential pools: set `api_key`, or use `codex_oauth_credentials` with server login, relay login, or pasted credentials. Server login containers are named `pawflow-codex-login-*`; pool containers are named `pf-codex-pool-*`.

Operational notes:

- Configure `max_context_size` on the service unless the Codex app-server runtime reports the model context window.
- `compact_threshold_pct=0` means no proactive compaction; use a positive percentage such as `90` to compact before the provider hard limit.
- The provider prompt instructs Codex to use only the PawFlow MCP bridge for workspace reads, edits, shell commands, browser/screen actions, and web fetches.
- PawFlow keeps Codex app-server's native sandbox policy at `dangerFullAccess`; restricting app-server networking or filesystem policy can break the MCP bridge and provider tool stream. Native provider tool use is constrained by the provider prompt and made auditable in PawFlow's technical stream.
- If Codex still emits native `commandExecution`, `fileChange`, or `dynamicToolCall` items, PawFlow surfaces them in the technical tool stream instead of hiding them.
- Preemption uses app-server `turn/steer` for active turns.

### Native Codex plugins

OAuth-mode Codex sessions can enable native Codex plugins (Linear, GitHub, Gmail, Google Calendar, Canva, ... from OpenAI's curated marketplace). Set `codex_plugins` on the `llmConnection` to a comma-separated list of plugin names, optionally qualified as `name@marketplace` (default marketplace: `openai-curated`):

```
codex_plugins: github,linear,gmail
```

PawFlow emits a `[plugins."<name>@<marketplace>"]` entry per plugin in the session's generated `~/.codex/config.toml`. Plugins are authorized at the ChatGPT account level, so this only applies to OAuth credential mode (API-key mode has no account plugins). The generated `config.toml` is now a managed section between markers: anything codex itself or the user writes outside the markers (for example plugin state from `codex plugin install` run inside the session slot, which is persistent per conversation/agent) is preserved across session restarts.

## Codex Interactive

`codex-interactive` runs the real Codex TUI in tmux inside a pooled container
and keeps it alive across turns, exactly as `claude-code-interactive` does for
Claude. Where `codex-app-server` speaks a protocol, this provider watches a
program: PawFlow reads the turn from a local MITM that observes Codex's own
`/responses` stream, and drives the session by pasting into tmux.

Use it for new Codex agent services. It is the recommended Codex surface and
replaces the legacy `codex-app-server` agent transport while reusing the same
credential pool.

Credentials come from the **same pool as `codex-app-server`** — there is no
separate Codex credential provider. Point `credential_service_id` at an
`llmCredentialOAuthProvider` whose provider is `codex-app-server`, or set
`api_key` for key-based auth.

Endpoint selection:

- No `base_url`: OAuth/subscription traffic goes to ChatGPT's Codex backend,
  API-key traffic to the public OpenAI API. Neither path mutates
  `OPENAI_BASE_URL`.
- With `base_url`: it must be `http(s)` and carry a hostname, or the session
  refuses to start. Codex always talks TLS to the local MITM, which then uses
  the configured upstream scheme — so an `http://` upstream is supported
  without weakening the CLI-facing connection.

Operational notes:

- The container image is `PAWFLOW_CODEX_IMAGE` (default
  `pawflow-claude-code:latest`); pool containers are tagged `codexi`.
- One user-visible turn can contain several `/responses` exchanges — around MCP
  calls, for instance. A Responses terminal event closes one exchange; the
  Codex `Stop` hook closes the turn. Token usage is summed across the
  exchanges, which is what each of them is actually billed.
- Opening a `/responses` WebSocket is transport setup and does not start or
  reactivate a user turn. Codex can open one for a native recap after `Stop`;
  that activity must not create an active-agent capture or consume a scheduled
  continuation. `UserPromptSubmit` arms real turns over new or reused sockets;
  source timestamps prevent delayed lifecycle events from reopening a completed
  turn or closing its successor.
- `PreCompact` and `PostCompact` hand native compaction to PawFlow even when
  the turn is being captured without a streaming worker. The capture uses the
  same forced compaction procedure as `/compact`: reserve the context operation,
  recheck capture ownership, persist unfinished text and thinking blocks, flush
  accepted messages, and check that enough history exists before retiring the
  native session. A failed flush or insufficient history leaves that session
  intact. Ownership is checked again after the flush; eviction uses the exact
  session token, including in the Antigravity pool, so a replacement survives.
  After retirement, a final writer barrier precedes PawFlow compaction.
  The synchronous caller receives the actual completed, error, or skipped
  outcome; only background HTTP operations return accepted. Successful compaction resumes
  with a fresh session and `initial_context`. Failed compaction and a user force
  stop do not trigger a restart; a superseded capture cannot compact its replacement.
- Native Codex plugins work here as they do for `codex-app-server`: `codex_plugins`
  is offered on the service for both Codex providers. See
  [Native Codex plugins](#native-codex-plugins).
- Default model `gpt-5.5`, same as `codex-app-server` (`config/default_models.json`).
- The session is persistent per (user, conversation, agent, service slot) and
  survives across turns; the first turn on a fresh process carries the full
  initial context, later turns are deltas.
- Preemption sends the new message into the live turn (`send_interrupt`), and a
  force stop kills the session outright — a non-forced cancel does nothing, by
  design.
- Image attachments are materialized in the session's `.pawflow_vision`
  directory and included as local file references on cold starts, ordinary
  live preempts, and captured tmux turns without a registered worker. An
  image-only message follows the same path. FileStore reads retain the
  requesting user and conversation scope; failed materialization leaves the
  message queued instead of acknowledging a text-only delivery.
- Set `max_context_size` on the service and use `compact_threshold_pct` for
  proactive compaction, exactly as for `codex-app-server`.
- Like every CLI provider, it obeys the cold/delta rule in both directions:
  launching a process means a cold start and a full context, finding one alive
  means a delta. See [Agent System](AGENT_SYSTEM.md).
- A cold Codex session waits up to 12 seconds for the current launch's UUID
  thread-writer lock and two stable tmux observations of a live, input-enabled
  pane outside copy mode with the application cursor visible. This is the cursor
  Codex exposes for an editable composer; no model, version or other rendered text
  participates. The wait is advisory. After the single `paste-buffer`, a chip,
  running turn or direct pane reaction proves transport. Submission then uses the
  bounded Enter sequence and waits for the exact `UserPromptSubmit` digest or
  corresponding MITM `/responses` request. The event queue is never consumed by
  this check, so the normal turn coordinator still receives the complete stream.
  Large pastes receive a proportionally longer bounded acknowledgement window; a
  fragmented submit or an unacknowledged prompt fails explicitly instead of
  being reported as a successful turn.
- A live Codex preempt waits for the editable-composer signal after its single
  `Escape` key and before loading the paste (a second `Escape` would open
  Codex's backtrack overlay, where `Enter` rewinds the conversation; see
  `docs/CLAUDE_CODE_INTERACTIVE.md`). If the composer does not return,
  the preempt is refused before mutation and its pending-queue rescue remains
  available for replay after the active turn.
- Codex's `.codex/sessions/**/rollout-*.jsonl` supplies the interactive context
  gauge after each exchange: `last_token_usage.input_tokens` is the current
  prompt occupancy and `model_context_window` is its native window. The
  cumulative `total_token_usage` is billing data and is never used for the
  gauge. The rollout is still not the submit control signal: the exact hook and
  MITM request are already ordered live events for the driven session.

Known limitations:

- The turn ends on the Codex `Stop` hook, an abort, or a stream error. Once the
  first proxy event has been observed there is no inactivity ceiling inside the
  coordinator, so a session that wedges without emitting `Stop` is ended by the
  agent turn timeout rather than by the provider. `claude-code-interactive`
  behaves the same way.
- Native Codex plugins require OAuth credential mode; API-key mode has no
  account plugins.

## Compaction Summarizer

`system.summarizer_service` selects both the compaction budget source and the client that executes summary generation. The summarizer re-resolves the configured service for each compaction call and replaces stale in-memory clients when the service provider changed, so switching from a CLI service to an API-compatible service such as DeepSeek cannot silently keep running the old CLI provider.

All summarizer providers use the same `compact_result` tool contract. Provider call scope (`call_user_id`, `call_conversation_id`, and `call_agent_name`) is passed uniformly so API providers and CLI providers receive equivalent identity context.

`embedding_llm_service` is a separate optional parameter for vector embeddings used by memory tools. Point it at an `llmConnection` service whose provider/base URL exposes an OpenAI-compatible `/v1/embeddings` endpoint. The service's optional `embedding_model` field selects the embedding model; when empty, PawFlow uses the client default embedding model. If `embedding_llm_service` is unset or unusable, memory embedding falls back to the local MiniLM embedder when available.

## Background Compaction Settings

Background bucket compaction reads its tuning values from the configured `summarizer` service. The old `pawflow.bg_compact.*` global/user/conversation parameter namespace is not a configuration surface anymore.

Configure these fields on the `summarizer` service:

| Field | Default | Meaning |
|---|---:|---|
| `l1_trigger_msgs` | `150` | Shared-message count used for a normal level-1 bucket and the message-gap trigger. |
| `bucket_target_tokens` | `2000` | Target token size passed to the summarizer for level-1 buckets and rollup summaries. |
| `header_budget_tokens` | `30000` | Nominal pyramid header token budget before rollup pressure is considered. |
| `rollup_trigger_count` | `30` | Object-count ceiling; above this the builder consolidates old buckets. |
| `tail_reserve_msgs` | `10` | Recent shared messages that are never bucketed and remain in the post-compact tail. |
| `tail_token_budget` | `20000` | Estimated transcript-token budget since the last pyramid coverage. |
| `token_trigger_fraction` | `0.7` | Fraction of `tail_token_budget` that triggers async background bucketing. |
| `bulk_catchup_multiplier` | `5` | Empty-pyramid shortcut threshold: `l1_trigger_msgs * multiplier` enables one large catch-up bucket. |
| `partial_min_msgs` | `5` | Minimum bucketable shared messages for a partial bucket. |
| `min_input_multiplier` | `4` | Minimum useful shared input as `bucket_target_tokens * multiplier` before token pressure can submit a job. |
| `chars_per_token` | `3.5` | Estimation ratio for background trigger and overshoot calculations. |
| `overshoot_warn_multiplier` | `1.5` | Warn when a produced bucket/rollup summary exceeds target tokens by this multiplier. |
| `header_char_multiplier` | `3.0` | Converts `header_budget_tokens` into the estimated character threshold used for rollup pressure. |

Invalid service values are ignored with a warning and the default is used for that decision. Integer counts must be non-negative for `tail_reserve_msgs` and positive for the other count/token fields; multipliers and fractions must be positive.

## Gemini And Antigravity

PawFlow has two Gemini-backed CLI provider surfaces:

- `antigravity-interactive`: the default for Gemini subscription accounts. It runs the real Antigravity CLI (`agy`) in tmux, observes the provider stream, and uses PawFlow MCP tools.
- `gemini`: the Gemini CLI stream-json provider. Use it when a Gemini Pro account or workflow specifically requires Gemini CLI behavior.

Both use either API-key auth or the shared Gemini OAuth credential pool. `antigravity-interactive` is not a separate credential provider; it reuses `gemini_oauth_credentials`.

Credential inputs:

- `GEMINI_API_KEY` or service `api_key`
- `GEMINI_BASE_URL` from service `base_url` when using a compatible endpoint
- `credential_service_id` pointing at an `llmCredentialOAuthProvider` whose provider is `gemini` when using OAuth/login mode

Login options are the same as other credential pools: set `api_key`, or use `gemini_oauth_credentials` with server login, relay login, or pasted credentials. The credential service exposes both Gemini CLI server login and Agy/Antigravity server login; both write the same Gemini OAuth pool. Server login containers are named `pawflow-gemini-login-*`; pool containers are named `pf-gemini-pool-*`; Antigravity observer containers are named `pf-*-agyobs-*`.

Native Gemini CLI extensions: the session HOME is the persistent per-(conversation, agent) slot, so extensions installed there (`gemini extensions install <git-url>` run once inside the session container) live in `<slot>/.gemini/extensions/` and survive restarts — PawFlow's generated `settings.json` does not touch that directory. There is no declarative `gemini_extensions` service parameter yet: unlike Codex plugins (account-level) and Claude Code plugins (settings-driven auto-install), Gemini extensions require an on-disk install step the CLI has to run itself.

Operational notes:

- Gemini sessions live under the Gemini CLI tmp/chat layout, not the Claude/Codex project layout.
- Antigravity sessions live under `data/runtime/sessions/antigravity-observer/...` and use `agy --dangerously-skip-permissions` inside the shared CLI image.
- Gemini stream-json is one-shot stdin. Preemption kills the active process and resumes from the provider session; it should not write to a closed stdin.
- Configure `max_context_size` unless the Gemini CLI reports the context window.
- A `gemini` llmConnection also serves as the credential source for realtime voice sessions (`realtimeVoiceConnection` with `protocol: gemini_live`). That path calls the Google Live API directly over WSS — it requires `api_key` to be set on the connection (the OAuth pool is CLI-only). See [Media Tools — Realtime Voice Conversation](media_tools.md#realtime-voice-conversation).

## Tooling Differences

| Capability | Direct API providers | CLI providers |
|---|---|---|
| Tool calls | Native PawFlow tool/function calling | Provider CLI plus PawFlow bridge/MCP where applicable |
| Conversation state | PawFlow builds the context | Provider CLI may keep and resume its own session |
| Preemption | Queued or provider-specific | Provider-specific; Claude interactive and Antigravity interactive can inject/control live tmux sessions, Codex app-server uses `turn/steer`, Gemini CLI uses kill/resume where needed. A dead interactive container/tmux terminates the active turn even during post-Stop draining, so status indicators cannot remain stuck. |
| Containerization | Optional | Recommended for isolation and reproducibility |
| Context window | API/model metadata or service config | CLI-reported window or mandatory service `max_context_size` |

## Security Notes

- CLI providers are powerful coding agents. Run them in containers for public or multi-user deployments.
- Browser-accessible provider login, code-server, terminal, VNC, and port-forward URLs should be capability-token protected.
- Relays expose only the directory passed to the relay. Execution on a relay must remain an explicit `--allow-exec` decision by the user/operator.
- Secrets should be stored through PawFlow secret storage, not committed in deployment JSON.

## CLI Workspace Fallback Mounts

CLI providers normally access project files only through PawFlow MCP tools. For compatibility with provider-native filesystem tools that cannot be fully disabled, server startup can control fallback workspace bind mounts:

```bash
pawflow start --workspace-mount off|ro|rw
```

If the flag is omitted, `PAWFLOW_CLI_WORKSPACE_MOUNT` is used. The default is `rw`.

When enabled, new Claude Code, Codex, and Gemini provider containers mount the default relay workspace at `/workspace`. All linked relays with a local `host_root` are also mounted under `/relay/<relay-id>`. Read-only mode appends Docker `:ro`; read-write mode allows provider-native tools to write through the fallback mount. Changing relay bindings invalidates affected live CLI sessions so the next session receives fresh mounts. If an affected agent turn is active, PawFlow defers the invalidation until that worker exits; linking, unlinking, or changing the default relay must never kill its live tmux or strand Active Agents status.

## Default Models

When an LLM service has no explicit `default_model`, the per-provider default
comes from the first source found:

1. `PAWFLOW_DEFAULT_MODELS_FILE` (env var, explicit path);
2. `<data dir>/system/default_models.json` — runtime override, survives upgrades;
3. `config/default_models.json` — shipped with the release (seeded into the
   `/app/config` bind mount on first Docker boot);
4. builtin fallback in `core/llm_client.py` (kept in sync with the shipped file).

The file is a flat JSON object mapping provider type to model id, e.g.
`{"anthropic": "claude-fable-5", "claude-code": "best"}`.

## Documentation Checklist For New Providers

When adding a provider, document:

1. service type and required secrets;
2. supported model names and default model;
3. whether it is direct API or CLI-backed;
4. login modes and credential file locations;
5. streaming and tool-call behavior;
6. preemption/resume behavior;
7. session persistence behavior;
8. container requirements and image names;
9. context-window source and compaction behavior;
10. known limitations.
