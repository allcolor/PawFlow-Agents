# PawFlow Agent System

Workflow agent definitions may declare `runtime_defaults.kind: workflow` with
an exact versioned `flow_fqn`, input and terminal ports, and a preemption policy.
When attached to a conversation, PawFlow resolves the visible flow through
conversation, user, then global scope, validates its `agent_workflow` contract,
and stores the resolved scope plus a SHA-256 `ResourceRef`. Prompt-only agent
definitions and clients that omit `runtime_kind` retain the existing LLM path.

The first-party Media Studio resource is a Workflow Agent bound exactly to
`pawflow.agents.media-studio:1.0.0`. It rejects unrelated intent before media
access, freezes scoped service capabilities, uses canonical durable forms and
confirmations for missing fields/scenarios/voice consent, resolves one exact
media service revision, and appends every FileStore output to immutable project
lineage. Its production branches cover image, video, ComfyUI or generic audio,
speech, authorized voice cloning, and closed-recipe FFmpeg composition. The
installable package is `pawflow.media-studio:1.0.0`; its nine English colored
functional frames are presentation metadata, while FlowDefinition remains the
only executable graph.
Legacy PlanStore cutover begins with a read-only WP9 preflight. It inventories
every per-plan JSON record, derives ownership from its storage path, validates
the embedded conversation identity, classifies all seven legacy lifecycle
states, and records a canonical source digest. Active records require exact
adapters for every assigned agent and verifier; mid-step and verification
records additionally require an explicit checkpoint mapping. Missing mappings
block activation, while unresolved identities on terminal history are retained
as warnings. Importing the preflight module never writes or activates migration
state.

The preflight report can be prepared in a `PlanMigrationManifestStore`. Prepare
rechecks every canonical source digest and backs up the exact source bytes
atomically. Activation rechecks blockers and source digests again, records every
created artifact, and is idempotent. Rollback removes recorded artifacts in
reverse order and restores exact legacy bytes only before the first
post-activation write; that first write permanently fences rollback. Preparing
or inspecting a manifest never switches runtime readers or writers.

Published agent workflows are statically rejected when their declared ports do
not match `inputPort`/`outputPort` tasks, when a task cannot reach the terminal,
or when they contain unbounded cycles or unsafe source/script/agent tasks. Flow
versions referenced by conversation agents cannot be deleted. A PFP workflow
agent must bundle its exact flow and declare that flow object's ID in
`requires`; selective installation refuses the agent when the flow is omitted.
With the server capability enabled, the experimental runtime executes one
isolated exact-version batch per turn. It supports `checkpoint`, `queue`, and
`restart` preemption, uses a closed first-party task catalog, injects an
immutable `WorkflowRunContext`, reasserts reserved identity attributes at every
task boundary, and publishes only bounded progress. Workflow ingress is recorded
in a SQLite `AgentInboxStore` before its idempotent transcript append. Pending
items are claimed with renewable crash-recoverable leases; only turn IDs named
by the validated terminal are acknowledged, after the assistant row commits and
before the correlated `done` event. Unanswered claims are released for a
successor. `receiveAgentMessages` can lease ordered messages and preserves
attachments. Force stop cancels the generation and discards only inbox entries
at or before its cutoff, so a racing later arrival is retained.

Workflow runs are authoritative in SQLite rather than inferred from worker
threads. `WorkflowRunStore` persists the exact request, flow digest, parameters,
permission mode, service and authorization snapshots, generation, active lease,
claimed IDs, step cache, ordered lifecycle events, structured last error, exact
retry checkpoint, and recovery count. A task failure explicitly marked retryable
pauses the current generation as `retryable_failed`; its pre-attempt FlowFile and
task ID are committed before the worker exits. Manual retry CASes that same run
back to `running` and reinjects the checkpoint at that task. It never allocates a
new run or changes provider idempotency keys. Duplicate retry requests lose the
CAS and start no worker. Non-retryable, unsafe, invalid, and uncheckpointed
failures remain terminal `failed` runs. Legacy
records without a permission mode migrate to `read_only`, so recovery cannot
widen their authority. Terminal completion is
a recoverable saga: the coordinator CASes `running` to `committing`, stores
the stamped assistant payload plus stable event ID, appends the message
idempotently, acknowledges only answered claims, delivers the durable outbox
event, and only then CASes to `completed`. A crash at any boundary resumes the
same identities. Completed runs are immutable, while a stale generation becomes
`superseded` without releasing or rewriting successor state. Startup repairs
committing runs before restarting the newest accepted or running run from its
stored input, permission mode, and exact flow. Waiting and `retryable_failed`
runs are restored as active dormant owners without consuming a worker; time
spent paused is added back to the run deadline when a signal or retry resumes it.
Startup also releases `wr_` inbox claims whose run is no longer recoverable,
while preserving live and committing-run claims; a malformed recovery record is
failed and released without preventing the remaining runs from resuming.

Declarative workflow proposals use a separate `WorkflowProposalStore` review
record and `FlowRunStore` one-shot lifecycle. The proposal pins every planner and
user handoff to an exact draft revision plus SHA-256 digest; saving a newer draft
invalidates acceptance but does not transfer the turn until **Send to planner**.
Approval revalidates and publishes that exact revision as an immutable
conversation-scoped flow, snapshots fresh authenticated authority, and starts one
uniquely identified `durable_one_shot` run. Before publication, every root,
inline-group, and referenced-subflow task must declare workflow-safe capability
metadata. The accepted FlowRun persists the resulting effect ceiling together
with secret-free revisions of every visible service. The coordinator reconstructs
that typed authority for each start or recovery, authorizes every task attempt,
and propagates the same bounds plus the distinct FlowRun terminal context through
`executeFlow`; a headless `ask` decision fails closed. Replay keeps the frozen
execution ceiling while requiring a fresh user authorization reference.
`completeFlowRun` commits the sole typed terminal into a durable outbox. Delivery projects only coarse run state
back into the proposal and portable UI surface, then acknowledges the event;
task progress remains authoritative in the executor and run record. Missing
proposal rows leave events pending for repair. Start failures become durable
failed runs rather than stranded approved proposals. Terminal proposal cards
retain scoped inspection and replay actions; replay uses the same exact flow
digest, a new run identity, and fresh authorization. The Web card derives a
bounded parameter-free mini graph from the current draft at render time, while
VS Code and PawCode use the same semantic fallback without a second executable
proposal format.

The global `pawflow.agents.wiki:1.0.0` workflow is the first production
reference. Every interactive request first passes a bounded structured LLM
intent gate. Requests wholly dedicated to project-wiki inspection, audit,
documentation, or maintenance continue; general coding, UI, deployment, debug,
or mixed requests receive an orientation response before any project scan.
The classifier may only reduce the configured batch size. It cannot change the
relay, root, services, permissions, or `write_mode`. The original accepted
request is then included in extractor and writer prompts as a focus constraint.

The deterministic tasks scan only the linked relay (`local=false`),
snapshot and fetch bounded dirty sources, validate strict extractor/writer and
optional reviewer schemas, compare source hashes again before applying, lint,
and format the terminal response from actual commit receipts. The writer returns
pages only; the validator derives `processed_sources` exactly from the selected
snapshot, so model-generated paths can neither be acknowledged nor trigger a
spurious out-of-snapshot warning. The no-change and superseded branches bypass
all extraction/writer/reviewer LLM nodes after the intent gate. Conversation runs persist one normal
assistant result; `silent_maintenance` runs use the same durable terminal saga
and inbox acknowledgement but intentionally write no assistant row and publish
no unsolicited chat `done` event.

Automatic project maintenance has a server-owned staged cutover. A
`write_mode: shadow` binding runs the exact Wiki Agent flow through patch
validation and the same source-byte CAS check, reports the pages and sources it
would change, and writes or acknowledges nothing. The scheduler continues to
use the legacy maintainer unless `PAWFLOW_WIKI_WORKFLOW_CUTOVER=1` is present
in the server environment. After operators validate shadow runs, that flag
switches automatic maintenance to the exact
`pawflow.agents.wiki:1.0.0` flow with
`invocation_mode: silent_maintenance`; request payloads cannot enable it.
The scheduler supplies the explicit request `Refresh the project wiki from
pending relay changes.`, which passes the same intent gate. The presence of a
Wiki Agent in a conversation does not by itself switch automatic maintenance:
the environment cutover flag alone selects workflow versus legacy execution.
Submission fails closed if the authenticated authority, conversation agent,
selected relay, summarizer LLM service, or exact flow binding is missing or has
changed. Removing the flag restores the legacy scheduler path on the next run
without changing stored wiki data or durable workflow records.

The agent-resource API exposes a redacted workflow catalog for authoring. It
lists every visible exact version that passes the production `agent_workflow`
validator, applies conversation/user/global precedence, and returns only flow
identity, scope, ports, contract parameters, preemption policies, and allowed
effects. The add-agent dialog uses that catalog to render typed parameters and
capability-filtered service references, run limits, and preemption controls. It
never receives task bodies, prompts, embedded services, or package metadata;
the completed binding is validated again by the server before persistence.
The New Flow dialog also offers an Agent workflow starter with declared entry
and terminal ports, safe request/response stages, bounded preemption policies,
and editable graph layout. Draft Validate and Publish both invoke the same
agent-workflow validator, so unsafe tasks, port mismatches, unreachable
terminals, and unbounded cycles appear in the existing diagnostics drawer.
Workflow-agent context menus expose a redacted run inspector. It shows exact
flow identity, status, generation, aggregate usage, durable terminal state, and
ordered stage events without request bodies, source text, prompts, credentials,
or service snapshots. The recovery control is rendered only for the current
recoverable generation and reports a conflict if another worker wins the
durable reacquisition race. While open, the inspector follows matching workflow
progress events and polls as a fallback; an event received during an in-flight
snapshot schedules an immediate follow-up rather than being lost. Structured
agent messages and tool arguments are displayed as labelled sections and lists,
not as editable JSON text, while the projection remains bounded and redacted.

## 1. Overview

An **agent** in PawFlow is an LLM with a tool-use loop. It is not an abstract framework concept -- it is a concrete runtime: the agent receives a user message, builds a context (system prompt + conversation history), calls the LLM, executes any tool calls the LLM requests, feeds the results back, and repeats until the LLM produces a final text response with no further tool calls.

The core implementation is `AgentLoopTask`, a composite task assembled from mixins:

- **AgentCoreMixin** -- the execution loop itself
- **AgentContextMixin** -- context building, system prompt injection, tool configuration
- **AgentStreamingMixin** -- background thread execution, SSE streaming
- **AgentCompactionMixin** -- context size management, progressive clearing, summarization
- **AgentIdentityMixin** -- agent identity, multi-agent message differentiation
- **AgentSideChannelsMixin** -- BTW queries, broadcast to all agents
- **AgentActionsMixin** -- server-side command dispatch (slash commands)
- **AgentPollerMixin** -- scheduled/deferred message processing
- **AgentSerializationMixin** -- message serialization/deserialization
- **AgentUtilsMixin** -- shared helpers

The flow pattern is: `httpReceiver -> agentLoop -> handleHTTPResponse`. The agent returns an immediate ACK to the HTTP caller, then runs the LLM loop in a background thread, publishing results via SSE (Server-Sent Events).

Non-HTTP clients use the same runtime contract through `core.agent_runtime_api`.
For example, the Telegram client flow normalizes Telegram updates into an
`AgentRequest`, submits it to the live `AgentLoopTask`, and waits for the
correlated `done` event using the request `turn_id`. The conversation event bus
still broadcasts every event by `conversation_id` to all connected clients; the
`turn_id` is only reply correlation for transports that need to answer a
specific inbound message.

### Durable UI surfaces

Tasks and Workflow Agents can publish a validated `pawflow.ui-surface.v1`
document through the context-bound `present_ui_surface` tool or
`core.ui_surface_store.publish_ui_surface`. The registry stores
the latest monotone revision per authenticated user and conversation, and every
client reloads the same producer-independent state through `ui_surface_list`.
Semantic fields and server-dispatched actions are the portable baseline. Webchat
may select a signed PFP component declared by the package manifest; VS Code uses
the semantic form fallback; PawCode renders the semantic state and explicit
handoff/action information. A component never grants action authority: the
declared dispatch still enters the normal authenticated server handler, including
the PFP extension namespace and its installed permissions.

### Workflow-agent rollout contracts and routing seam

The workflow-agent and collaboration/tool-safety rollout has a WP0 contract
foundation. It defines immutable, versioned schemas for turn identity,
authorization, tool effects and lifecycle, exact resource references, run
projections, bounded groups, workflow requests/results, inbox records, and
workflow run events/errors. These models reject unknown versions, unknown
fields, missing identities, invalid state transitions, and contradictory safety
metadata.

WP1 adds the workflow routing seam. Workflow is a permanent runtime kind; its
definitions, bindings, and dispatch path do not depend on a server rollout
flag. WP3 lazily registers the process-resident adapter for workflow instances;
existing `llm`, `external_mcp`, and
`external_agui` runtimes remain on their characterized direct paths. WP4 adds
durable inbox receipts, boot reconciliation, lease recovery, explicit one-shot
`PendingQueue` migration, and a behavior-compatible SQLite facade activated
only for migrated callers. Legacy LLM agents continue writing JSONL by default;
there is no dual writer. WP5 adds the authoritative run store, active
generations, terminal CAS/outbox protocol, restart-from-input recovery,
idempotent step-result cache, retention, and conversation-deletion cleanup.
WP6 requires every workflow task to declare a non-empty shared effect set, an
idempotency class, an authorization target kind, and an explicit workflow-safe
marker. Publication rejects undeclared, forbidden, out-of-ceiling, and
contradictory tasks. The continuous executor revalidates the declaration and
the current authorization revision immediately before every attempt, enforces
permission mode even when no policy-gating service is bound, constrains user,
conversation, relay, service, and filesystem targets to the immutable run
snapshot, and records a redacted authorization event. PFP task proxies are
workflow-safe only when their package carries the identical validated
`workflow_capabilities` declaration.

The tool-free group vertical slice stores reusable definitions as
`agent_group` resources and binds them to exact conversation instances through
`bind_agent_group`. Binding pins each public agent definition, LLM runtime
configuration, compatible API service, and service-definition revision. A
run revalidates those identities and snapshots them again before starting the
exact first-party flow
`pawflow.agents.group-deliberation:1.0.0`. `list_agent_groups` exposes visible
resources and their binding state.

Group participants receive only the initiating request, explicit attachments,
public agent instructions and parameters, group policy, and bounded shared-room
posts. WP6 does not load private transcripts, memory, diary, tools, delegation,
or user-messaging capabilities. Selection and presentation order are
deterministic, rounds and parallelism are bounded, provider usage is checked
against the remaining group allocation before the idempotent step result is
committed, and `completeAgentTurn` remains the only terminal writer. Participant
posts are run-inspector events, not assistant transcript rows.

See `docs/WORKFLOW_AGENTS_IMPLEMENTATION_PLAN.md` and
`docs/AGENT_COLLABORATION_AND_TOOL_SAFETY_PLAN.md`.

---

## 2. Agent Configuration

### Agent Definitions (`config/agents.json` and ResourceStore)

Agents are stored as resources in the `ResourceStore`. Global agents are defined in `config/agents.json`; users can also create per-user agents. Each agent definition has this structure:

```json
{
  "name": "assistant",
  "description": "Default general-purpose assistant",
  "prompt": "You are a helpful assistant.",
  "llm_service": "${llm_default_service}",
  "model": "",
  "tools": [],
  "max_depth": 1,
  "timeout": 120,
  "_scope": "global"
}
```

**Fields:**

| Field | Description |
|-------|-------------|
| `name` | Unique agent identifier (case-insensitive). Used in routing and multi-agent conversations. |
| `prompt` | The system prompt. This is the agent's personality and instructions. |
| `llm_service` | Reference to an LLM service (supports expression language: `${var_name}`). Determines which LLM provider and model the agent uses. |
| `model` | Optional model override. If empty, uses the service's default model. |
| `tools` | Optional list of tool names to restrict the agent's toolset. Empty = all tools available. |
| `max_depth` | Maximum sub-agent delegation depth. |
| `timeout` | Request timeout in seconds for LLM calls. |
| `description` | Human-readable description. |
| `_scope` | `"global"` (available to all users) or `"user"` (private to one user). |
| `assigned_skills` | Optional package defaults copied into each new conversation instance. Runtime assignment does not modify the reusable definition. |

**Scoping:** Agent keys in `agents.json` use the format `__global__:name` for global agents or `userid:name` for user-scoped agents. The system resolves agents by checking user-scoped first, then global.

### Creating Agents

Agents can be created through:
- Editing `config/agents.json` directly (global agents)
- The `/agent create` chat command
- The `manage_resource` tool (the agent can create other agents)
- The admin UI

When `manage_resource` creates an agent from inside a conversation, the new
definition also becomes a member of that conversation, with the
`llm_service`, `model`, `tools` and `max_depth` given in `data`. When
`data` names no `llm_service`, the member inherits the calling agent's
service; with neither, the call fails before anything is written. Creating a
member never changes the conversation's selected agent. Deleting an agent
reaches the scope the definition lives in (a conversation-scoped definition
is deleted from its conversation) and removes the member from the
conversation; if it was the selected agent, another member is selected, and
deleting the only member is refused before anything is deleted.

A conversation member is an instance of a definition, and its name may
differ from the definition's (instance `GameDev2` running definition
`claude`). `list_resources` returns each member's `definition`. In the
webchat, the agent context menu's View definition and Edit definition
entries open that definition. Every other entry (conversation config,
tool/MCP overrides, skills, select) acts on the instance.

### LLM Service Reference

The `llm_service` field points to an LLM-capable service: a direct
`llmConnection`, a composite `llmAggregator`, or an adaptive `llmRouter`.
Built-in direct providers are
`openai`, `openai-responses`, `anthropic`, `claude-code`,
`claude-code-interactive`, `antigravity-interactive`, `codex-app-server`,
`codex-interactive`, and `gemini`; OpenAI-compatible
and Anthropic-compatible endpoints use `base_url` on the corresponding direct
API provider. For new agent services, use `claude-code-interactive` and
`codex-interactive`; `claude-code` (`cc -p`) and `codex-app-server` are legacy
agent transports retained for existing configurations. An `llmAggregator` consults its configured advisor connections in
parallel and passes their internal plans to its final connection. An
`llmRouter` snapshots exact scoped child references at the start of a turn and
selects them with an ordered, round-robin, sticky-round-robin, or least-recently-
used policy. A healthy route stays fixed through all LLM/tool iterations. On a
classified provider failure, PawFlow cold-starts the next snapshotted child from
the latest persisted context; cancellation and force stop never penalize health.
Expression
language references like `${llm_default_service}` are resolved at runtime from
the expression cascade: flow -> conversation -> user -> global.

Conversation agent instances may also set
`flash_delegate_llm_service`. When present, `flash_delegate` uses that
LLM-capable service instead of the instance's `llm_service`; when it is empty,
the existing inheritance behavior is preserved. This is required for published
MCP agents whose own runtime service is a non-LLM MCP transport. The external
MCP source identity is retained for routing and attribution.

A flash agent (`<creator>::flash::<name>`) is a sub-agent run, not a
conversation agent, so a result addressed to it is never delivered by starting
a conversation turn under its runtime name: that turn has no agent config and
fails with "No LLM service resolved". `route_flash_caller`
(`core/handlers/_spawn_delivery.py`) routes both a delegate reply and a
background delegate result addressed to a flash agent. While the flash agent
runs, the result joins its live-delegate queue, drained before its next
provider call. Once it has finished, the result goes to its creator, prefixed
`[Result addressed to your flash agent '<name>', which has already finished]`.

A conversation agent published as an inbound MCP client has
`runtime_kind: "external_mcp"`. PawFlow does not start its own LLM loop for
that agent. Webchat turns are accepted only while its remotely controllable MCP
terminal is active; the external client persists prompts and responses through
the conversation transport tools. Webchat persists the canonical prompt before
terminal injection, and a local message-id/hash marker prevents the client hook
from mirroring that same prompt. An unavailable registered client produces HTTP
503 rather than silently selecting an internal LLM service.

The same terminal route handles same-conversation delegates,
cross-conversation delegates, and inbound A2A turns. The injected request
`msg_id` is returned by the external client as `reply_to_message_id`; PawFlow
uses it to publish the matching runtime `done` event and to return a private
delegate result to either the calling agent or the originating published MCP
tool call. External MCP agents may be published through A2A only with shared
context. Isolated A2A publication is rejected because its internal conversation
cannot share the terminal-bound context stream safely.

A conversation member can instead use `runtime_kind: "external_agui"`.
PawFlow keeps the shared transcript as the source of truth, posts an AG-UI
`RunAgentInput` to its `agui_url`, and translates the returned SSE lifecycle into
the same events as a local agent. Text streaming, remote tool-call display, the
final durable assistant message, completion correlation, WebChat, and OpenSpace
therefore share one pipeline. Runs are serialized per conversation member and
never fall back to a local LLM. Its rows carry `source = {"type": "agent",
"name": <member>, "runtime": "external_agui"}`: the chat renders them in the
member's named block, and other agents receive them prefixed `[Agent X]:` like
any member's reply (published MCP agents use `runtime: "external_mcp"`).

The preferred configuration references a scoped `aguiConnection` service from
the instance's `agui_service`. A connection binds its endpoint to its
`auth_secret` (a SecretStore key, not a token), private/relay policy, timeout,
and maximum tool rounds. A direct agent-level `agui_url` is always public and
unauthenticated: conversation members with write access can edit the instance
configuration, so the Bearer secret and `allow_private` policy are honoured
only through a service whose owner fixed the endpoint they apply to. Agent-level
configuration accepts `agui_timeout` and `agui_max_tool_rounds`; zero or an
omitted value means unlimited, and only a positive configured value arms a
timeout or tool-round limit. Redirects are disabled and the URL
passes through PawFlow's relay-aware SSRF validation. Inline/URL attachments are translated into current AG-UI
`image`/`audio`/`video`/`document` parts with `mimeType` sources.

The names in the instance's `tools` list are the hard AG-UI exposure allowlist.
Only those schemas are sent to the remote agent. Calls are normalized, wrappers
are unwrapped and checked against the same allowlist, and PawFlow's normal
conversation/agent permission mode plus `ToolApprovalGate` runs before the
prepared call executes. Tool calls/results are durable conversation rows and
results are returned as `role: "tool"` messages in a bounded follow-up run.
History replay rebuilds assistant `toolCalls` from the persisted rows and drops
tool rows whose call is no longer present, so strict agents never receive an
orphan tool message; list-shaped user content is flattened to its text parts.

Each external member has a durable protocol document containing its stable
thread id, shared state, activity/steps, bounded remote message snapshot, usage,
and pending interrupts. `STATE_DELTA` uses RFC 6902; `RUN_FINISHED` interrupt
outcomes surface through the normal user-question UI and the next user answer is
sent in `RunAgentInput.resume`. Modern `REASONING_*`, legacy `THINKING_*`,
activity, step, raw/custom, usage, tool and message events are mapped into the
WebChat/OpenSpace event stream. Force-stop closes the active SSE response and
discards queued runs; text that already streamed is persisted even when a run
ends in an error or a force-stop, each turn is settled exactly once, and the
protocol document is saved once per run rather than per event. PawFlow's canonical transcript is never replaced by a
remote `MESSAGES_SNAPSHOT`.

Modern activity snapshots are retained per `messageId` with their
`activityType` and structured `content`; `ACTIVITY_DELTA.patch` is applied as
RFC 6902. Event metadata is kept separate for text, reasoning, tool calls, and
the run lifecycle, while `REASONING_ENCRYPTED_VALUE` remains opaque and durable.
Chunk events may omit identifiers after their first fragment. Tool calls that
already have a remote `TOOL_CALL_RESULT` are display-only and are never replayed
through PawFlow; only unresolved calls matching the instance allowlist enter the
local approval/execution loop. A2A publication of an external runtime requires
`context_policy: "shared"` so its scoped configuration and protocol document
remain attached to the source conversation.

---

### 2.x Policy gating

A conversation (`gating_link` action, extra `gating_binding`) and/or an agent
instance (`gating_service` in its conversation config) can be bound to a
`gating` service that decides `allow` / `deny` / `ask` for every relevant tool
call against the user's actual request (root message plus later corrections,
versioned in an authorization context). The agent gate can only tighten the
conversation gate; structural guards (read-only, explicit deny, catastrophic
commands, protected paths, capability-widening tools) are never weakened.
Without a binding nothing changes. See `docs/POLICY_GATING.md`.

## 3. Agent Loop

The execution cycle follows this pattern:

```
User message
    |
    v
_prepare_agent_context()       -- Build full context (system prompt, history, tools)
    |
    v
_run_agent_loop()              -- The core loop
    |
    +---> LLM call (with tools + messages)
    |         |
    |         v
    |     Response has tool_calls?
    |         |
    |    YES  |  NO
    |    |    |    |
    |    v    |    v
    |  Execute tools   Final text response
    |    |              |
    |    v              v
    |  Append results   Publish "done" event
    |    |              Return
    |    v
    +--- Loop back to LLM call
```

### Key loop behaviors:

1. **Iteration limit**: `max_iterations` is unlimited when omitted or zero. Only a positive value explicitly configured by the user limits the loop.
2. **Consecutive tool limit**: `max_consecutive_tool_calls` is likewise unlimited by default and becomes a ceiling only when explicitly configured.
3. **Response budget**: `max_tokens` is unlimited when omitted or zero. A positive configured value limits only the visible terminal answer and is enforced afresh after each tool turn.
4. **Cost budget**: Provider usage has no implicit per-run cost ceiling. A positive user-configured `max_budget_usd` covers total provider usage, including reasoning and tool-call turns.
5. **Generation tracking**: Each conversation+agent pair has a generation counter. If a new message arrives (bumping the generation), the current loop detects staleness and can yield.
6. **Queue-based messaging**: New user messages do not cancel the running agent. They are queued and processed after the current turn completes. For Claude Code providers, messages can be injected directly into the active session (preemption). At turn end, the final drain serializes the exact unhandled user-message delta and sets `_retrigger_after_done`; the streaming wrapper then re-runs the loop and **re-checks the flag after every retrigger** (bounded at 5 per idle transition). A live CLI receives only that delta. If a cold context is corrected to a live-session delta during the retrigger, the rebuild uses the same serialized messages and suppresses reinjection of the stale wake FlowFile payload. A retrigger turn's own final drain can pull in fresh messages — e.g. a delegate result landing mid-retrigger — and a one-shot check used to drop them silently: they were already out of the PendingQueue (so the post-idle wake saw nothing) but no turn ever answered them. Delegate-result preemption therefore always schedules a coalesced pending wake after enqueue; an active caller defers it and an idle caller consumes it, including when teardown races the delivery check. The drained batch decides only the **next turn's mode** (`_alc_apply_queued_delegate_turn_mode`); the loop snapshots the completed turn's mode before the drain and uses that immutable owner for delegate terminal delivery. This prevents an interleaved human or tmux message from retroactively turning a completed shared-delegate response into a normal agent response and orphaning its `task_id`. Next-turn selection replays the trigger-site rule: any human message in the batch yields a visible user turn, otherwise the newest external request yields an isolated `external_request` turn, otherwise the newest delegate request yields a private `delegate_reply` turn, otherwise a user turn; the previous turn's mode is never inherited and a stale DELEGATE MODE hint is stripped from the system message. Human precedence matters because a message reaching a running delegate turn only lands in that turn's context: letting the newest queued delegate broadcast re-select `delegate_reply` routed the agent's replies privately to the delegator, starving the webchat until a force stop. Which trigger may reach a running turn is decided by `can_preempt_running_turn` (`tasks/ai/agent_streaming.py`). An agent trigger whose mode, source or task differs from the running turn's is queued ("mode mismatch"). A human message is never delayed: it preempts a `user` turn and a `delegate_reply` turn alike, exactly as typing into the CLI terminal (grab) does, and the running turn keeps its `delegate_reply` owner so the delegator still receives its terminal reply. Only an isolated `external_request` turn still queues a human message, because its context belongs to the external caller.

   Force stop is also a durable queue boundary. It persists conversation and
   per-agent creation-time cutoffs before clearing pending work, and
   `PendingQueue.enqueue` performs the cutoff check and append under the same
   queue lock used by cleanup. A live-preempt request blocked inside a failed
   provider can therefore return after cancellation without recreating its old
   rescue message or scheduling a ghost wake; messages created after the stop
   remain eligible for the next user turn.
7. **Multi-round**: `max_rounds` is unlimited when omitted or zero; a positive user-configured value limits consecutive autonomous turns.
8. **One iteration owns one heartbeat**: the heartbeat is a thread started per iteration, covering the LLM call and the tools. `_alc_iteration` starts it and stops it in a `finally`, because the body leaves by five different returns — a compact restart, a cold restart, an overflow retry, a break, the normal end — and by any exception the turn raises. Stopping it at each return is how threads were left behind, one per attempt, all publishing for the same conversation. The body still stops it early on purpose before the end-of-iteration bookkeeping; the handle is cleared on stop, so the `finally` then finds nothing to do and it is never stopped twice.
9. **Tool scope isolation**: API-provider dispatch forks the tool registry immediately before execution and configures the fork with the current user, conversation, agent, client, and model. Handler objects therefore never share mutable conversation scope across concurrent turns; referenced services, locks, caches, and registry hooks remain shared intentionally.

### Message persistence

Every assistant message and tool result is persisted to the conversation store via `ConversationWriter` as it is produced. SSE events are published in parallel so the UI updates in real time. Context-internal messages (compaction acknowledgments) are never persisted to the transcript.

Before a provider request, PawFlow validates strict tool-call adjacency. A
preempt may persist the resumed user message before all in-flight tool results;
the context builder moves any existing results directly behind the matching
assistant `tool_calls` message in call order and inserts an explicit
cancelled-result placeholder for a call whose result was never persisted. This
keeps OpenAI-compatible histories valid without discarding the resumed message.

`ConversationWriter` runs one daemon thread per conversation behind a FIFO queue. `enqueue()` is non-blocking for throughput, so on process exit the queue may still hold items. The signal handler in `cli.py` calls `ConversationWriter.shutdown_all(wait_timeout=...)` **before** `os._exit(0)` to drain every queue - without this, in-flight writes die with the daemon thread and messages are lost. `shutdown_all` returns `False` if any queue times out; the caller logs this as data loss.

### Agent hooks

Agent hooks are repository resources of type `agent_hook`, scoped like other repository resources (`global`, `user`, or `conversation`). The Resource Panel exposes an Agent Hooks repository section for create/edit/delete and PFP-imported hooks. Conversation configuration only stores bindings in `conversation_hooks`: hook name, enabled flag, priority, optional event filters, optional agent/tool filters, and fail policy. It does not embed hook code.

Runtime hook events are:

| Event | Timing |
|---|---|
| `pre_tool_call` | Before a provider/API/relay tool call is executed. Can block the call or replace `tool_name`/`arguments`. |
| `post_tool_call` | After tool execution and secret redaction. Can replace the result returned to the LLM. |
| `pre_user_message` | Before a user message is persisted or queued. Can block or rewrite the message content. |
| `post_llm_message` | Before an assistant message is persisted. Can block or rewrite content/thinking. |
| `post_llm_thinking` | Before assistant thinking is persisted. Can rewrite thinking text. |
| `pre_compact` | Before context compaction. Can block compaction or add compact instructions. |
| `post_compact` | After compaction has produced the replacement context. The payload includes `compacted_messages` and a compatibility alias `compacted`, both as serialized message dictionaries. |

Hook code returns a JSON object shaped as `{"decision":"allow|block|replace","reason":"optional","payload":{...}}`. Empty event/agent/tool filters mean all. `fail_policy: "closed"` blocks the triggering operation when the hook fails; the default is fail-open. PFP hooks are installed as `agent_hook` runtime objects and run through the same signed package runtime bridge as package tools. Inline source hooks run through the restricted `execute_script` sandbox path, not through auto-detected user relays.

---

## 4. Context Management

### System Prompt Construction

The system prompt is assembled in layers during `_prepare_agent_context()`:

1. **Identity block** -- `[SYSTEM IDENTITY]` prefix with agent_id, model, provider, nickname, and multi-agent differentiation rules.
2. **Agent prompt** -- The `prompt` field from the agent definition.
3. **Security directive** -- Anti-injection rules for tool output content.
4. **Secrets directive** -- Rules about never leaking secret values.
5. **Behavior rules** -- Narration requirement, read_history hint, resilience style.
6. **Relay context** -- Connected relay services, filesystem roots, docker/local modes.
7. **Identity suffix** -- Ephemeral model/provider/service metadata (injected at call time, never persisted).
8. **Dynamic cognition/work state** -- memory, diary, knowledge graph,
   relay-scoped project structure/wiki freshness, todo state, and a content-free
   scratchpad topic hint. On CLI providers these are serialized into the cold
   bootstrap; on API providers they are **not** part of the system prompt (see
   *Prompt cache prefix* below).
9. **Availability-aware tool-selection hint** -- A compact comparison of the
   ambiguous delegation, work, waiting, and cognition families, generated from
   `core/tool_selection.py` using only tools present in this agent's filtered
   registry. Exact parameters remain lazy.
10. **Plan mode directive** -- If plan mode is active, the primary planner may use `ask_user` or `request_confirmation` to resolve material ambiguity, then must call `create_plan` and wait for approval before executing or using any other tool. Read-only advisors remain non-interactive.
11. **Claude Code rules** -- For CC providers, rules about using MCP tools exclusively.

### Prompt cache prefix

Provider caching is prefix-based: a single changed byte in the system block
invalidates the system block, the tool definitions **and every message behind
them**. On a long conversation that is the difference between paying for a few
hundred tokens and re-reading the whole history.

The rule is therefore: **anything that can change between two turns of the same
conversation must not be in the prefix.** Three such things exist, and all are
merged into the *last user message* by `_alc_inject_dynamic_metadata()`, after
all cache breakpoints:

- the current date/time and the context-usage gauge;
- the cognitive digests (memory, diary, KG, project structure/wiki), which are
  rebuilt from live stores and therefore move on any `remember`,
  `diary_write`, `kg_add` or graph rebuild.
- the active durable todo list, which changes on each `todolist` mutation.
- the scratchpad hint (count, expiry, topics only), which changes on each
  `scratchpad` mutation. Scratchpad note bodies are never injected.

CLI providers keep the digests and todo state in the cold-start bootstrap file;
the same text would otherwise be echoed in the prompt handed to the CLI binary,
and those runtimes manage their own caching.

### Durable Todo Lists

`todolist` is the universal lightweight work-state tool. It supports
`create`, `update`, `list`, and `get`, with `pending`, `in_progress`,
and `completed` statuses. `create` accepts an initial `status` and defaults to
`pending` only when it is omitted. Each list is scoped by the required
`(user_id, conversation_id, agent_name)` tuple and stored in the indexed SQLite
database `data/runtime/todolists/todos.sqlite3`. On first open, legacy per-agent
JSON documents are imported in one transaction and removed only after the
database commit succeeds. Todo state remains separate from memories and
orchestrated plans. The `list` action accepts `status`, `query`, `limit`, and
`offset`; pages contain the matching status counts, total, and `has_more` flag.

Every prepared API/stream turn receives all active items plus the five most
recently completed items in dynamic context. A cold CLI session receives the
same block in `initial_context.md` before the Bootstrap Contract. A warm CLI
session is not reprompted solely because todo state changed; the agent can query
the authoritative store through the tool.

The cold-start Bootstrap Contract makes unfinished work actionable: unless the
latest user request supersedes, redirects, or cancels it, the agent resumes and
executes every pending or in-progress todo. Listing unfinished items without
working on them does not satisfy the contract.

The cold-start prompt and the contract state where the file comes from: PawFlow
wrote it from its conversation store when it (re)started the CLI session, its
System Instructions are the operator's configuration, and the PawFlow tools it
names (todolist, schedule_continuation, read_history, ...) are served by the
PawFlow MCP server. A latest request that is a PawFlow `[System: ...]` notice
(resume after a cancellation or restart, scheduled wake-up) means: resume the
task in progress, including one another agent delegated. Without that, two
Sonnet agents cold-restarted on 2026-09-29 read the file as a prompt injection
and asked what to do instead of resuming their delegated task.

In a cold CLI bootstrap, a prior tool result already stored in the same
conversation contributes up to 2,000 characters and a transcript reference.
The model can call `read_history(action="read", from_msg_id=..., offset=...)`
when it needs the remaining text. Each request reads at most 16,000 characters
and provides the next offset. Current-turn results and results without a
durable reference are kept in full. The stored transcript is the source of the
exact result. A cold CLI bootstrap with a marked current request drops trailing
assistant text without tool calls, which can be left over from cancellation.
In a running delegate loop, an image the model has seen becomes a text
reference for subsequent iterations.
Stateless provider calls also use the preview for stored tool results before
the active user message when the conversation owner can call `read_history`.
Persistent delegates use it for results from earlier runs when that tool is
available. This projection keeps current results complete and leaves the
transcript available for exact retrieval.

### Scratchpad

`scratchpad` is temporary working state, not a second memory or todo system.
It stores expiring notes in
`data/runtime/scratchpads/scratchpads.sqlite3`, scoped by the required
`(user_id, conversation_id, agent_name)` tuple. Notes support CRUD, text search,
tags, pagination, and TTLs from 1 to 720 hours.

The note body is never injected into a model prompt. A non-empty scope contributes
only a compact hint containing the count, earliest expiry, and up to five topic
labels. The model calls `list` or `get` when a topic is relevant after
compaction or resume. Todo remains the authoritative incomplete-work ledger;
memory stores durable facts; diary stores durable first-person agent experience.

Claude Code interactive may use its native `TaskCreate` and `TaskUpdate`
tools. The event service records the native call, waits for its successful
`tool_result`, then mirrors the mutation into the same `TodoStore`.
`tool_use_id` makes replay idempotent, while the native task ID is retained as
`external_id` so later `TaskUpdate` calls resolve the same PawFlow item.
Failed native calls never mutate the store.

The webchat action dock exposes a read-only Todo List dialog for the selected
agent. Its internal `list_todos` action resolves the conversation owner before
reading the same `(owner_user_id, conversation_id, agent_name)` scope, so an
authorised reader of a shared conversation sees the owner's list rather than an
empty list in the reader's namespace. The dialog separates in-progress, pending,
and completed items into counted tabs, searches the indexed fields after a short
debounce, and loads bounded 20-item pages on demand. Request generations discard
late responses after a search, tab switch, agent switch, or close. Store values
are rendered with DOM `textContent`; the dialog cannot create, update, or delete
tasks.

The common agent policy tells every agent to create and maintain this list
proactively for multi-step, compaction-prone, deferred, or background work. The
current item is marked `in_progress` before substantial work and completed as
soon as its outcome is verified. Trivial one-step answers do not create noise in
the store.

### Passive Continuations

Long operations must not keep an agent turn alive through repeated waits or log
polling. Work expected to take more than about 60 seconds is started in the
background with durable output; the agent records the pending verification in
`todolist`, calls `schedule_continuation` with a precise resume plan, reports
status to the user, and ends the current turn. The persisted continuation wakes
the same conversation later and survives a server restart. Blocking `Monitor`
is reserved for operations expected to finish within 60 seconds or for a useful
immediate success/failure pattern.

The FileStore reference returned by a background Bash call has limited
retention. It is stored in its own category (`bash_bg_output`, seven-day TTL),
not as a per-turn `tool_result`, so the cleanup that runs when the launching
agent ends its turn does not delete it while the command is still running; the
TTL, a conversation reset, or a manual FileStore cleanup may still remove it
before a scheduled wake-up. Long commands must therefore redirect stdout/stderr and
persist their final exit status to stable workspace files before launch (for
example `.pawflow-runtime/<job>.log` and `.pawflow-runtime/<job>.status`). The
continuation reads those workspace files; the temporary `fs://filestore/...`
reference is only a convenience for same-session checks.

What stays stable, deliberately: the tool list is exactly two meta-tools
(`get_tool_schema`, `use_tool`) regardless of what is installed, so tool
definitions never move mid-conversation.

`core/cache_diagnostics.py` watches for breaks — a significant drop in
`cache_read` tokens — and names the cause (system prompt, tools, model, or
prefix restructuring). Its state is keyed **per conversation**: one
`LLMConnection` service owns a single `LLMClient` shared by every conversation
using it, so a single slot would compare one conversation's turn against
another's and report a break on every switch. Observed hit rates are visible in
the usage dashboard (`cache_read / (tokens_in + cache_read)`).
Anthropic-compatible provider logs use that same denominator; cache-creation
tokens are reported separately and never turn a partial hit into a false 100%.

### Project Instructions (`{agent_name}.md`)

If a file named `{agent_name}.md` exists in the relay filesystem root, its content is injected into the context as project instructions (after the system prompt, or after a conversation summary if one exists). This allows per-project, per-agent customization without modifying the agent definition.

Independently of the per-agent file, the relay project scan (`action_project_context`) reads `.pawflow.md`, `CLAUDE.md`, and `AGENTS.md` from the project root (5 KB cap each), and the filesystem service renders each one as a `### <name>` section of the project prompt supplement, in that order. `AGENTS.md` is the agent-facing counterpart to `CLAUDE.md`: put operational instructions for agents there (e.g. the pointer to the release-procedure wiki page).

### Programmable Skills

Skills are effective only when they are listed in `assigned_skills` on the target entry in the conversation's `conv_agents` roster. The identity is `(conversation_id, instance_name)`: assigning a skill to `assistant` in one conversation never changes another `assistant` instance or the reusable agent definition. An agent definition or package may declare default `assigned_skills`; PawFlow copies those defaults when it creates a conversation instance. PawFlow does not inject a separate conversation-level `active_resources.skills` list. Assign or remove skills with `/skill assign @agent @skill` and `/skill unassign @agent @skill`.

Assigned skills are lazy-loaded. Assigning a skill writes a lightweight context message to the target agent and rebuilt system prompts include only an availability manifest with the skill name and description. The full skill prompt is returned only when the agent calls `load_skill(name="skill-name")`, and `load_skill` refuses skills that are not assigned to the current agent. Updating a skill writes a lightweight context message to assigned conversation agents telling them to reload the skill if needed; deleting or uninstalling a skill removes it from visible agents' `assigned_skills` and writes the normal removal context message. Users can also invoke a visible skill immediately with `/skill run [@agent] <skill> [args...]` or the shortcut `//<skill> [@agent] [args...]`; this does not persist assignment, and queues the rendered skill prompt as a user message for the selected or explicit target agent.

Assigned-skill v2 is available permanently. Existing conversations select v2 reads only when they have an active `resource_bindings_v2` migration marker; no server rollout flag is involved. `manage_resource(action="inspect_skill_bindings", resource_type="skill")` reports the redacted state and counts. `manage_resource(action="migrate_skill_bindings", resource_type="skill")` performs a serialized, idempotent preflight and activation: every legacy assignment is expanded to an exact scope, owner/package identity, version, and digest; unresolved, duplicate, invalid, or changed bindings block the whole activation without altering legacy runtime behavior. Activation rechecks both the roster and resource identities before one atomic marker write. A marker whose legacy roster later drifts fails closed and must be remigrated rather than silently falling back by name.

`invocation_policy_override="auto"` follows the normal manifest and `load_skill` path. Both `explicit_only` and `disabled` are excluded from the model's assigned-skill manifest and assigned-skill load path. An `explicit_only` skill remains available only through an explicit user invocation such as `/skill run`; the assignment itself never advertises it to the model. `manage_resource(action="rollback_skill_bindings", resource_type="skill")` restores legacy reads only before the first successful v2 assignment mutation. That first write records `first_write_at`, increments the mutation revision, removes the rollback snapshot, and makes rollback unavailable.

Skill directories are bind-mounted read-only into CLI provider containers under `/skills`, mirroring the server repository layout (`/skills/global/<name>`, `/skills/users/<uid>/<name>`, `/skills/users/<uid>/<conv>/<name>`). The scope parents are mounted once, so a skill assigned mid-session — or a skill run one-shot while unassigned — becomes visible without recreating the container. `SKILL.md` content is delivered to the agent verbatim — PawFlow does not substitute placeholders. The skill's mounted directory is given as an explicit `Skill directory:` line, and `/skill run` adds an explicit `Arguments:` line; asset references such as `${CLAUDE_SKILL_DIR}/scripts/foo.py` are read by the agent against that stated directory. The loaded skill block also appends a `### Skill assets` section that enumerates every file bundled with the skill and inlines small text assets (≤12 KB each, ≤48 KB total) — a context-only fallback so the assets remain usable when the skill directory is not mounted (e.g. an agent with no connected relay).

Skill names follow the Agent Skills spec: lowercase letters, digits and single hyphens, at most 64 characters, and must not contain the reserved words `anthropic` or `claude`; descriptions are capped at 1024 characters. Skill directories, `SKILL.md`, and bundled assets are written world-readable (`0o755`/`0o644`) so the CLI provider container (uid 1000) can read the mounted skill tree. The optional `allowed-tools` frontmatter field is surfaced to the agent as advisory guidance — a preferred-tools hint — not an enforced restriction: PawFlow does not filter the tool registry while a skill is active.

Untrusted or imported skills are reviewed before create, update, and import through the configured `summarizer` service. The summarizer points to the selected `llmConnection`; PawFlow passes package content as data and calls the reviewer with `tools=None`. If no effective summarizer LLM is configured, skill writes and imports fail closed instead of persisting unreviewed content. `manage_resource(action="review", resource_type="skill", data={...})` returns the same review report without writing the skill. Agents can use `manage_resource(action="assign_skill"|"unassign_skill", resource_type="skill", agent_name="...", skill_name="...")` to change `assigned_skills` through the same live notification path as `/skill assign` and `/skill unassign`. Executable package content is reviewed through the same path and never becomes server-side Python code.

External Agent Skills can be discovered with `/skill search` or `manage_resource(action="search_marketplace", resource_type="skill", source="codex|claude|hermes|openclaw|all", query="...")`. Import uses `/skill import` or `manage_resource(action="import_marketplace", resource_type="skill", source="...", ref="...")`. The importer accepts known marketplace refs and GitHub tree URLs, fetches the complete bounded skill directory including binary assets, requires a UTF-8 root `SKILL.md`, stores provenance and package hashes, and reviews the full package before writing. `allowed-tools` and bundled scripts are never trusted as permissions; review-blocked packages and packages requiring human review need an explicit force flag after inspection.

PawFlow Packages (`.pfp`) extend import/export beyond single skills. A signed `.pfp` contains `pfp.json`, `pfp.lock.json`, `signature.ed25519`, and content objects such as agents, prompts, skills, themes, task definitions, flows, service definitions, tools, service providers, and flow task providers. `/pfp inspect` and `manage_package(action="inspect")` return a selectable install plan; `/pfp install` writes only selected objects and records per-object provenance so update/uninstall can reason about ownership. Agents with `assigned_skills` require those skills to be installed already or selected from the same package. `/pfp export` automatically includes skills referenced by exported agents. `/pfp update` updates previously installed objects from the same package and skips locally modified resources unless forced. Decentralized package registries are static JSON indexes managed with `/pfp registry add|list|remove`; `/pfp search` searches configured registries and registry SHA-256 values pin downloaded artifacts. Code-bearing package objects are never imported as Python server code: they execute through the relay Python runner, and host tool/service calls are brokered through declared grants and `PackageCapabilityBroker`.

### Context Loading

Messages are loaded from the conversation store with these strategies:

- **Shared context**: The default -- all messages from the conversation, filtered for the active agent.
- **Diverged context**: Per-agent context that has been manually edited or diverged from shared history.
- **New agent context seed**: The first message routed to an agent that has no private context yet (a new agent, a flash agent, a published MCP agent) first seeds that context with the compacted shared context (`load_compacted_shared_for_agent`): the shared summary pyramid as the leading context pair, then only the `shared.jsonl` rows after the pyramid's `last_seq`, read from the end of the file and personalized for the agent. The raw shared log is never copied whole.
- **Preloaded messages**: For task sub-conversations that have their own isolated message store.
- **Claude Code session resume**: If the CC provider has an active session, context loading is skipped (CC manages its own context).

### Context Compaction

When the context approaches the LLM's context window limit, PawFlow compacts it automatically. The compaction pipeline has multiple stages, from least to most destructive:

#### Stage 1: Time-based micro-compaction
After a conversation idle gap (default: 60 minutes), old tool results are replaced with `"[Old tool result content cleared]"`, keeping only the most recent results intact.

#### Stage 2: Progressive tool result clearing
Old tool results are deterministically truncated in passes:
- Pass 1: Results > 500 chars truncated to 200 chars
- Pass 2: Results > 100 chars truncated to 50 chars
- Pass 3: All remaining old results replaced with `"[result cleared]"`

This deterministic approach preserves the message prefix across calls, maximizing KV cache reuse.

#### Stage 3: Summarization
If progressive clearing is not enough, older messages are summarized:
1. The system selects a split point (keeping at least 25 recent conversation messages).
2. Old messages are converted to text and written to FileStore.
3. A summarizer LLM reads the file via a paginated tool loop, then calls `compact_result` to return the summary.
4. The summary replaces old messages as a `[Conversation summary]` user message, followed by an `"Understood."` assistant acknowledgment.

#### Stage 4: Force fit
As a last resort, messages are brute-force truncated: per-message character budgets (recent messages get more budget), then middle messages are dropped entirely, keeping only system prompt + last N.

### Auto-compact trigger

After a stateless API compaction, the active loop adopts the replacement even when summary and bridge messages increase the message count. Token size governs compaction, not message count. Adoption retires that agent's previous native request measurement and recalculates the gauge from the replacement context; the old request must not trigger another compact after every appended result. Other agents' measurements and CLI session measurements are unaffected, and the next API response supplies a new native measurement with a continuing revision counter.

Proactive PawFlow compaction is controlled by the selected LLM service's `compact_threshold_pct`. `0` disables proactive PawFlow compaction; a positive value compacts when the estimated context reaches that percentage of `max_context_size`. Claude Code's own compact boundary can still fire independently, and PawFlow handles provider-triggered compact events by compacting PawFlow context and restarting the provider session.

An agent loop resolves its LLM service when it starts and keeps it for every iteration. The restart after a provider-triggered compaction (a native compact boundary or PawFlow's own threshold handoff) is the exception: once the compacted context is adopted, the loop rebuilds it through the ordinary cold path, `_prepare_agent_context(force_cold=True)` as for `ColdStartRequired`, and rebinds to the result. The provider therefore restarts on the service as it is now: an edited `max_context_size`, `compact_threshold_pct` or `cli_environment` reaches a stateful CLI agent that keeps working at its next compaction, and that compaction still runs at the old threshold. An API provider compacts in place, without a restart, and keeps its loop's service until the loop ends. The rebuild loads the compacted context only: the request that started the loop, any preloaded or retrigger input and the cancel checkpoint were consumed before the compaction. Task sub-conversations keep the service their loop started with, because the poller builds their context on the parent conversation and points it at the task afterwards.

A provider rejection classified as `context_overflow` forces compaction before the single retry, even when the estimated input is below the proactive threshold or proactive compaction is disabled. The provider can reserve a large output allowance or use a different tokenizer, so its refusal overrides the local estimate. The retry uses the reduced context instead of resending the rejected history unchanged.

Manual `/compact` is not a separate compaction implementation. It calls the same store-backed procedure as provider-triggered compaction: `_compact()` assembles the shared pyramid header and a bounded raw tail, persists the replacement context, and the caller only differs in how the trigger was initiated.

The raw tail comes from the transcript, personalized for the agent being compacted (`load_transcript_tail_for_agent`). Delegate rows (`source.type == "agent_delegate"`) get the same per-agent copy that `_route_delegate_message` wrote live: the sender keeps its row as `[delegate <from> → <to>]:`, the receiver gets it as a user turn (`Here is agent '<from>''s reply to your delegate:` / `Here is a message from agent '<from>':`), other agents see requests only as `[<from> to agent <to>]:`, and rows written by older builds with `delegate_visibility: "self_only"` stay with the responder. A rebuilt context never replays another agent's reply as the receiver's own assistant turn.

A turn started by a delegate message (`_turn_mode.type == "delegate_reply"`) is the responder's own work. `_alc_append` stamps every row it writes as an ordinary agent row, `{"type": "agent", "name": <responder>, "visibility": "target_only", "delegate_reply_to": <caller>, "delegate_task_id": <task>}`: transcript and the responder's own context only. `target_only` keeps it out of `shared.jsonl` (`filter_for_shared`), out of peers' transcript views, and the webchat renders it as the responder's normal activity, outside the delegate frame. A CLI provider flushes text and tool calls separately, so no text segment can be known to be the final answer when it is appended; the caller therefore receives exactly one reply, built at turn end by `agent_core` from the turn's last text (`_delegate_reply_text`). That reply (`role: "user"`, `source.type: "agent_delegate"`, `kind: "reply"`, `target_agent: <caller>`) is persisted once as a `display_only` transcript row with a `new_message` event, whichever delivery path runs (preempt a running caller or wake an idle one), and closes the delegate frame in the webchat. The conversation writer never prewarms an agent context for a `display_only` row: prewarming seeds a missing context from the whole shared log, and a reply row addressed to a flash caller would otherwise create that flash agent a full copy of the parent's shared context.

The responder's turn is stored as canonical rows, like any own-context write: the anchor plus its `thinking` and `tool_call` child rows (`parent_message_id` = anchor). A delegate-mode turn that called tools therefore reloads with its tool calls, and its results are not dropped as orphans. The transcript tail keeps the same children for their author.

Background pyramid buckets are different from hot-path context compaction. They run asynchronously and only submit a summarizer call when the bucket input is useful: at least four times the L1 summary target (`BUCKET_OUTPUT_TARGET`, currently 2000 tokens). This prevents the background worker from spending an LLM call to summarize tiny slices after every few chat messages.

Summary health is visible in the conversation (`core.compaction_notices`). When a bucket summary fails (the summarizer raised, for example a quota or rate-limit refusal, or returned no summary), the first failure of a streak posts one system notice with the error; the next successful bucket posts a recovery notice with the number of failed attempts. Each failure also delays the conversation's next summary attempt: `60 s × 2^(n-1)` after the n-th consecutive failure, capped at 15 minutes (`SUMMARY_RETRY_BASE_SECONDS`, `SUMMARY_RETRY_MAX_SECONDS`); `maybe_trigger` submits no job before that delay has passed, and the next success resets it. A summarizer that refuses calls for hours is no longer retried on every new conversation row. Notices are `display_only` system rows: they keep their place in the transcript and never reach an agent context or `shared.jsonl`.

Hot-path compaction makes no LLM call, so a stalled pyramid cannot block it, but it cannot hide the loss either. After the tail walk-back, `_compact` measures the shared rows strictly between the pyramid's `last_seq` and the first kept tail row (every persisted row takes its seq from one per-conversation counter, so seq order is write order). A gap larger than what the background builder leaves unbucketed in normal operation (its `l1_trigger_msgs + tail_reserve_msgs` rows and its minimum input of `min_input_multiplier × bucket_target_tokens`) is reported twice: a `[History gap]` note in the compacted header tells the agent which seq range is missing and to use `read_history`, and a system notice tells the user which agent's compaction dropped how many messages. A failed gap check is logged and never aborts the compaction.

Independent contexts, such as task and isolated delegate sub-conversations, do not use the parent conversation's shared pyramid. When they cross the compact threshold, PawFlow summarizes the older head of that isolated context directly, keeps a raw recent tail, and writes the compacted result to the sub-conversation's private agent context. The transcript remains the faithful audit log; later task iterations resume from the compacted private context when it exists.

### Context-usage gauge (per-agent)

`tasks.ai.context_usage.compute_context_usage(conversation_id, agent_name, user_id=...)` is the single server-side calculation point for the gauge. It resolves the agent's LLM service, computes the effective context window, and returns `used / max / pct`.

The gauge never reads a conversation whole. An agent with a stored context is measured on that (compacted) context; an agent without one yet is measured on a bounded transcript tail (`load_transcript_tail_for_agent`, `_NO_CONTEXT_TAIL_ROWS`). Ephemeral helper calls -- package/skill review, memory extraction, the skill loop, `consult_agent`, `learn`, `conversation_search`, the project wiki -- pass `call_ephemeral_stream=True`; they are not agent turns and never record or publish a gauge (`NativeContextObservationMixin._record_response_context_usage`). Before this rule, a skill review published a gauge for the pseudo-agent `package-reviewer`, whose missing context fell back to the full transcript: on a 13 GB conversation that OOM-killed the server (2026-12-15).

Direct API providers count the full PawFlow provider context: the messages sent in the request plus the provider system prompt and tool definitions (`core/token_counter.count_context_tokens`).

Stateful CLI providers are measured, not reconstructed. The window belongs to the CLI session and holds what PawFlow cannot enumerate — the provider's own system prompt, its tool schemas, and whatever the agent chose to read. Each of the six CLI providers reports its prompt size after every exchange through `record_observed_cli_context` / `record_observed_wire_usage` (`core/llm_providers/cli_shared.py`), and that measurement is the gauge. PawFlow's own reconstruction of the stored messages is the fallback used until the first measurement lands — it is never `0` any more, so a provider that goes quiet cannot strand the gauge at an empty window. Once a session measurement exists, `compute_context_usage` neither loads nor counts the stored context (`cache_mode: "measured"`): the gauge refreshes on every appended message, and that recount cost up to a second of CPU per append, and tens of seconds with several CLI agents writing at once. Providers that also report their own window (Codex) supply the denominator through `record_observed_cli_window`, in preference to the configured `max_context_size`.

The stored PawFlow conversation is deliberately *not* what the gauge reports for a CLI provider: it is never sent anywhere in one piece, so compacting against its size would destroy history to protect a window that does not exist. What overflows is the CLI's own context, and that is what is measured.

The injected `Context: ~x/y` note derives from the same number, but it must read the gauge rather than recount what is being sent. On a warm CLI session `_alc_with_provider_system_prompt` drops the system prompt and the history the CLI already holds, so the outgoing provider context is only the turn's delta — counting it announced `~864/800000` to an agent whose session the gauge measured at `77965`, and `~602307` for the same conversation one restart earlier while cold. `_alc_inject_dynamic_metadata` therefore reads `compute_context_usage` on CLI providers, falling back to counting the provider context only when no measurement exists yet (cold start) — exactly the case where the provider context *is* the whole context. The API path still counts the provider context directly. The note's denominator stays local: `st._max_ctx` also budgets compaction and must not move with it.

Gauge updates are emitted as `message_meta` SSE events carrying `conversation_id` and `agent_name`, so the chat UI updates only the matching conversation and agent surfaces. `compact_progress`, `list_active`, and `list_resources` do not compute alternate live gauge values.
The bootstrap token count is stored as an integer-only map shared by reference
across all `LLMClient` call clones for a stream; the clone that writes the cold
session file and the resolver clone that renders the gauge therefore observe the
same baseline. Both `message_meta` and `done` preserve `cli_context_state` through
their SSE handlers, including authoritative `cold` zero after compaction.

The latest value is persisted under the conversation `context_usage` extra as a dict keyed by agent instance name: `{"<agent>": {"used": int, "max": int, "pct": float, "updated_at": float}}`. Persistence is per-agent and keyed on the instance name (not the definition), which means each Resource Panel agent card shows its own gauge and the header badge shows the gauge for `selectedAgent`.

While an agent is actively working, the Active Agents panel also shows a
`LIVE` badge after a warm CLI instance has been reused. The status applies to
Claude Code, Claude Code Interactive, Codex app-server, Codex Interactive, and
Gemini ACP. Interactive providers expose the badge without a restart control;
the panel only renders that control for providers with a dedicated restart
action.

The persisted entry is what `compute_context_usage` returns while no agent is running, so it must be invalidated whenever the thing it describes disappears. A CLI session dies with the server: `_prepare_agent_context` therefore calls `reset_cli_context_usage` as soon as it finds a CLI provider with no live session, persists the zeroed entry, and publishes it. Codex interactive can detect the same condition during page hydration because every warm session has a wire measurement on the service client; no active turn and no measurement means a cold post-restart process, so `list_context_usage` returns and persists zero before the next turn. Without these resets, a restart redisplays the dead session's percentage against a provider window nothing has filled yet.

**Two different quantities drive compaction, at two different moments, and both are correct where they apply.** While a CLI session is live, `_alc_maybe_auto_compact_after_append` evaluates `compact_threshold_pct` against `compute_context_usage` — the gauge itself. The provider window is what can overflow, so the provider window is what is watched, and a gauge reading below the threshold means no compaction will fire.

The whole stored agent context is measured at one place only: the cold-session branch of `_prepare_agent_context` (`_agentctx_p2`, gated on `not _cli_has_session`). That is the bootstrap moment, when the provider window is empty by definition and the quantity that matters is the size of what is about to be serialized into `initial_context.md`. A store above the threshold is squeezed before it is written.

The cold-session compact takes `max_context_size`, `compact_threshold_pct`,
`compact_target_tokens`, and token accounting from the selected agent's LLM
service. The summarizer service supplies only the model that writes summaries;
its own context budget must never replace the active agent service's budget.

Cold and live sessions use the same configured `compact_threshold_pct`; there
is no hidden cold-start threshold. A value of `0` disables proactive PawFlow
compaction in both phases. Both `_should_proactive_compact` and the `_compact`
call it guards read this value through `st._cold_start_trigger_fraction()`, so
the decision and the operation cannot disagree about the active threshold.

When the gauge and the compaction threshold appear to disagree, measure rather than reason: `python3 tools/gauge_probe.py <conversation_dir> [agent]` runs both counters over a stored agent context and reports how much of the difference the boundary accounts for. `UNEXPLAINED` must be 0; anything else means the gauge is losing messages. It also lists every *structural* bootstrap marker — a plain grep for the marker string is unusable, because it matches any message that merely quotes it, including tool output from reading this repository's own source. The probe is read-only, needs no network, and falls back to approximate counting when `tiktoken` is absent (the ratio between the two counters stays valid either way). A bare `.jsonl` path is accepted, which is how a version recovered from the conversation's git history is inspected.

### Cold start or delta — two cases, no third one

1. **No process running** → we launch one → that is a cold start → it receives the FULL context.
2. **A process is running** → it already holds the conversation → it receives the delta.

The context phase decides which case applies (`_agentctx_p1`, gated on the live registry), but the *provider* is what actually launches. Only the provider can find the process gone — it crashed, or its container was stopped — after the context was already built as a delta. Launching then would be case 1 carrying case 2's context: a fresh process handed a bare question, with no transcript, persona, skills or tool configuration.

So it does not launch. `_cli_require_cold_context` raises `ColdStartRequired`, `_alc_llm_turn` catches it and rebuilds the turn with `_prepare_agent_context(..., force_cold=True)` — case 1 through the ordinary cold path, nothing reassembled by hand — then runs the turn again. Nothing has reached the model at that point, so the restart costs no tokens. It happens at most once per turn: twice would mean the process dies as fast as we start it, and that must surface rather than spin.

**The rule has two directions, and both are guarded.** The paragraph above is one of them. The mirror is a turn built as a *cold start* whose provider then finds the process ALIVE, and it went unguarded for a long time: the provider simply sent a delta carved out of a context assembled for a launch that never happened. Nothing crashed, so nothing was noticed — but every message paid for the whole transcript being loaded and compacted for nothing, the gauge was zeroed against a session that never restarted, and the persisted session pointers were cleared and rewritten each turn. That turn was in neither case: cold start by its context, reuse by its execution.

`_cli_require_delta_context` raises `DeltaContextRequired` at every provider's reuse site, `_alc_llm_turn` rebuilds with `_prepare_agent_context(..., force_delta=True)` — case 2 through the ordinary path — and runs the turn again. Same shape as its mirror: the marker is flipped so the rebuilt turn is not bounced straight back, the caller's `release` hook gives back the live turn lock before the raise, and it fires at most once per turn.

`force_cold` and `force_delta` are callers, not extra states. Each is a turn that already knows which case it is in *because the provider observed it at launch time*, which outranks anything the context phase's probe concluded a second earlier. That is also why neither one re-runs the probe: it is precisely the probe's answer that was wrong.

**This is one rule, and every CLI obeys it — there is no per-provider variation.** Each provider asks at its own launch site, because that is where "we are about to start a process" is known, but the question and the answer are the same everywhere:

| provider | where it asks | what it gives back on refusal |
|---|---|---|
| codex app-server | before minting its MCP token, on the not-reuse path | the live session's `turn_lock` |
| gemini ACP | on the not-reuse path | the live session's `turn_lock` |
| claude-code interactive | `InteractiveClaudeCodePool.ensure_started(before_launch=…)`, before a credential slot is claimed | nothing is taken yet |
| antigravity interactive | `AntigravityObserverPool.ensure_started(before_launch=…)`, before the stale session is killed | nothing is taken yet |
| claude-code (`-p`) | on the not-reuse path, before spawning | nothing is taken yet |

claude-code (`-p`) used to have a *third* path, and it was the last provider that did: no live process, but a persisted session id, so it launched with `--resume` and a delta and let CC replay its own jsonl. That path is gone. Whether the jsonl still meant anything was decided by re-deriving CC's project-key algorithm and trusting a file only CC can validate; when CC declined it and started a fresh session instead, the `SESSION MISMATCH` check downstream merely logged it while the agent silently lost its history — and the stored id was then persisted as though it were sound, so every later turn resumed an empty session. There are two cases, and replaying a transcript from disk is not one of them: no live process means launch, and launch means the full PawFlow context, which is compacted, is ours, and does not depend on a file we cannot validate. `_cc_project_key` survives only to LOCATE a live session's jsonl for the preempt check.

The pools take a `before_launch` callback rather than asking themselves: they manage containers, not context policy, and they call it only when they are really going to launch — never on the reuse path, because a reused session's delta is correct and restarting that turn would be gratuitous.

An ephemeral call (compact, memory extraction, skill proposal, Wiki update, or
Skill Curator review) is exempt everywhere: it builds its own full text, but it
clones the LLM resolved by `summarizer_service`. Maintenance boundaries do not
accept the active agent client as an override. Interactive-provider calls use an
invocation-unique pool identity and destroy their exact container/session runtime
in `finally`; the boot orphan scan is a process-wide, one-shot safety net only.

`force_cold` is a third *caller*, not a third state: the turn already knows it is going to launch, so probing again could only answer "warm" and strip the context that launch needs.

Five invariants keep this honest.

**The delta marker belongs to the context, not to the service.** The client the context phase holds comes from the service registry and is shared by every conversation using that service, so a marker written there is read — or cleared — by whichever turn reaches it next, and the isolated clone is only made later, in `_alc_setup`. `_mark_context_as_delta` therefore records it on the build's state, `_prepare_agent_context` returns it as `_context_is_delta`, and `_alc_setup` stamps it on this turn's own clone. Nothing writes it on the shared client, so nothing has to remember to clear it either.

**The refusal gives back what the turn already took.** Both providers hold the live session's `turn_lock` when they ask, and their own `try`/`finally` has not started yet, so `_cli_require_cold_context` takes a `release` callback and calls it just before raising. The lock is an `RLock` and the retry runs on the same thread, which is what makes a leak invisible: the second acquisition succeeds, one `finally` releases one level, and the next turn on that session — on another thread — waits for a turn that ended long ago. Codex asks *before* minting its MCP token for the same reason. An ephemeral call is exempt: it builds its own full text, but it clones a client that may carry the marker, and bouncing it would restart a compact or a memory extraction as if it were the agent's own turn.

**The rebuild is adopted whole.** A rebuilt context brings its own client, tool registry, tool definitions and message list, so `_alc_rebind_context` rebinds all of them — including the clone boundary and the cancel/preempt registration — rather than patching a few fields. A loop left half on the old context executes tools through a registry the new context never configured, and force-stop reaches the clone of the context that was abandoned. The message list is replaced *in place*: `ctx`, the emitter and every closure built at setup hold that exact object. The turn keeps its own identity through the restart — iteration count, token totals, tools already called, its `/rewind` checkpoint.

**The restart is control flow, not work.** The iteration is counted before the provider is called, so the restart gives it back. Otherwise a turn with `max_iterations=1` ends there, having never called the model — and CLI providers deliberately synthesize no empty answer.

**The cancel checkpoint survives.** It is consumed on injection and is *not* cold-gated, so the rebuild is handed back what the first pass ate; otherwise a rebuilt turn silently loses its "continue where you left off" instruction.

The gauge reset sits *outside* the live-probe block for the same reason `force_cold` skips that probe: the pass that knows it is launching is exactly the pass whose stored gauge describes a session that no longer exists.

**A lookup is a use.** The idle sweeper reaps containers nobody asks for, and `last_used` is its only evidence, so every registry lookup that hands a container to a caller refreshes it (`CodexLiveRegistry`/`GeminiLiveRegistry.get`/`get_compatible`, `LiveSessionRegistry.get`/`find_for_agent`, and the CCI and Antigravity pools' `find_session`). Without that, a session at the end of its TTL could be found alive by the context phase and swept a tick later, before the provider claimed it. The TTL is unchanged: a session nobody asks for is still reaped on schedule, and an active turn is never reaped at all.

**The serialization is decided by the lookup, never by a stored id.** In `_cc_stream`, the full-context / delta branch runs *after* the live lookup and reads `st._is_reuse` only. `claude_session:<agent>` outlives the process it describes — a server restart leaves the extras behind — so a branch taken on that id built a delta, and the launch two blocks later handed it to a process holding nothing. The stored id still picks the credential slot to resume on; it decides nothing about what is sent.

**A credential slot is taken by a launch, never by a lookup.** `_setup_credentials` is a write — `.credentials.json` in the workdir, `self._current_pool_index`, and the persisted `claude_pool_idx:<agent>` — so it runs in the launch branch only, after the live lookup, exactly as `_codex_setup_credentials` and `_gemini_setup_credentials` do. The lookup asks about the *stored* slot; a reuse then adopts the live session's slot onto the client and writes nothing, because that process authenticated at spawn time and is still running on that account. Taking a slot first meant an adoption on another slot realigned the key, the local index and the extra while the client and the file stayed behind: `_recover_tokens` wrote one account's rotated tokens into another account's slot, an auth error refreshed or excluded the wrong credential, and the registry sweeper attributed the workdir to a third. On a multi-account pool that disconnects accounts the turn never touched.

**Both phases ask with the same inputs.** The context phase cannot know which credential slot `_setup_credentials` will pick, so it asks without one (`find_for_agent`). The provider therefore falls back to the same pool-agnostic lookup (`LiveSessionRegistry.get_compatible`) when its exact slot misses, and adopts the session *with the key it lives under* so `touch`/`evict`/`register` address the entry that exists. A provider that only ever asked for its own slot answered "cold" where the context phase had answered "warm", orphaned the live process and paid a cold retry every turn.

**A refusal still destroys what it refused to reuse.** `AntigravityObserverPool.ensure_started` drops an unusable session from the registry before it calls `before_launch`, so a refusal that skipped the kill left a live container nobody tracked and the cold retry started a second one beside it. `find_session` calls a session warm on the container alone while `ensure_started` also wants the proxy journal ready, so "unusable but alive" is an ordinary state, not a corner case. The kill is in a `finally`.

**A kill only unregisters what it is still holding.** That eviction-then-kill order leaves the key free while `before_launch` and the relaunch run, and the cold retry is precisely what fills it — so `AntigravityObserverPool.kill` pops the registry entry only when it is still identical to the session being killed. An unconditional pop dropped the *replacement* instead: a container running, no longer tracked, and therefore never reaped — the same orphan the `finally` above exists to prevent, reintroduced at the other end.

**A rotated token is rescued on a clock, not on a teardown.** Every CLI container refreshes its own OAuth token in-place, and Anthropic's `refresh_token` is single-use: the copy back to the pool slot is the only thing standing between a rotation and a logout on the next turn. Teardown used to be the only moment it happened, which made it depend on the server being alive to perform it — a hard kill, or an update whose Docker stop grace (10s by default) expires while `docker rm -f` works through the containers at up to 15s each, and the token dies with the container. So every live pool now also copies back on each sweeper tick, for the sessions it is *not* evicting, and `shutdown_all` takes every token before it kills anything. `recover_tokens_from_workdir` is idempotent per (workdir, slot) through the shared memo in `cli_shared` (`token_recovery_is_stale` / `note_token_recovered`), so a tick where nothing rotated writes nothing — codex keys its signature on the three values `auth.json` carries, never on the expiry it stamps fresh at each call.

**One lock owns the whole load/mutate/save cycle, and the memo means "it landed".** A pool update reads the entire pool, edits one slot and writes the whole pool back — into `GLOBAL_SECRETS_FILE`, itself read and rewritten whole, key by key. The writers are genuinely concurrent: the three sweepers tick independently, a refresh lands mid-tick, a login writes from another thread. Interleaved, the loser's snapshot predates the winner's edit, so saving it restores the *other* slot's previous token — already dead, for Anthropic, and the account is logged out for good once the container is gone. `cli_shared.credentials_pool_lock()` is therefore taken across load, mutate and save by every writer in all three providers (`_persist_tokens_to_service`, `recover_tokens_from_workdir`, `add_credential_to_pool`, `remove_credential_from_pool`). It is one lock for all of them on purpose — they collide on the secrets file, not on their own pool key — and reentrant, because a persist can fall through to `add_credential_to_pool`. `_persist_tokens_to_service` returns whether it wrote, and `note_token_recovered` is called only on `True`: a memo recorded for a write that never happened makes every later tick skip the slot, so the one failed copy is never retried.

**A container still up at boot is a zombie, and boot reaps it.** Nothing PawFlow starts may outlive it, so nothing is ever adopted back: the pools track sessions in memory only, and a surviving container would be invisible — never swept, never reaped, never recovered from — while it holds a credential slot and keeps writing into a session workdir the new process believes it owns. `core.docker_utils.reap_spawned_containers` is therefore called at *both* ends of the process, and it is deliberately the same function: shutdown keeps the promise, and boot keeps it on shutdown's behalf when the shutdown never ran (SIGKILL, a crash, an update whose stop grace expired). It runs before task registration, flow restore and boot-recovery — before anything can spawn a container or claim a slot.

**The label decides, and nothing else does.** Selection is one `docker ps --filter label=org.pawflow.server-id=<own>`, stamped at the spawn by `pawflow_container_labels`. Two wrong answers were tried before this one. Reaping by `pf-<server-id>-*` missed whole families, because the batch pools are named `pf-cc-pool-*` and the relays and logins `pawflow-*`. Widening to those generic prefixes was worse: they carry no server id, so on a shared Docker daemon the name match also selects another **live** PawFlow server's pools, relays and logins — and an unlabelled container is not an old build of ours to clean up, it is something this server did not start. Every family that spawns goes through `pawflow_container_labels`, so the label pass alone loses no coverage. Removals are counted from what `docker rm` echoes back, not from what was requested: a refusal is a non-zero exit and a line on stderr, never an exception, and counting the request would report a clean sweep while the zombie is still up holding its slot.

The residual window is what a zombie rotated between the last sweeper tick and its death — at most one tick, since the periodic copy-back above no longer waits for teardown.

---

## 5. Multi-Agent

PawFlow supports multiple agents in a single conversation. Each conversation tracks:

- `agents`: List of agents participating in the conversation.
- `agent`: The currently selected (primary) agent.
- `agent_nicknames`: User-assigned display names for agents.

### Message Differentiation

In multi-agent conversations, messages are prefixed so each agent can distinguish who said what:

- **Own messages**: `role=assistant` with no prefix -- the agent's own past responses.
- **Other agents**: `[Agent X]: ...` -- context from another agent, not instructions.
- **Task results**: `[Agent X in Task t_xxx]: ...` -- results from task sub-contexts, context only.
- **User to self**: No prefix -- the agent MUST respond to these.
- **User to others**: `[User to agent X]: ...` -- context only, the agent must NOT act on these.

### Delegate Reply Context

Shared `delegate` calls keep a full audit trail in the transcript while keeping
the caller's LLM context compact. The delegate target keeps its complete private
context, including intermediate assistant messages, tool calls, and tool
results. The caller receives the original delegate request and only the final
synthesized reply from the target; the target's intermediate assistant blocks,
tool calls, and tool results are not appended to the caller's private context.
Delegate replies are never projected into shared context.

Delegate observability uses that same durable transcript as its source of
truth. A shared request and the turn that answers it carry the same
`task_id`: every row of that turn, tool calls and intermediate messages
included, is tagged as a reply to it, so the request is `running` from the
target's first row and finished on the turn's `turn_final` row. A target
answers one turn at a time, so its next row under another `task_id` also
finishes a turn left without that marker; the caller's copy of a reply
delivered while it was busy can finish a request but never extends one. A
target does not always answer under the request's own `task_id`: it answers
a batch of queued requests under the newest one, a message injected into its
running turn under that turn's `task_id`, and it may answer the caller with a
new delegate. `delegate_status` therefore reads the target's pending queue
(`PendingQueue.peek`): a request still in it is `pending`, one it took is
`read` until the target writes to the caller, then only counted under
`consumed`. Matching replies on `task_id` alone had listed 342 answered
requests as pending, and counted 7,192 as stale, for one coordinator agent
(2026-10-24). Its 117,938-character status exceeded the 50,000-character
tool-result cap, so the agent received a FileStore pointer instead. Replayed
on that conversation's delegate rows, the fixed status took 17,272
characters: 27 live entries, the 100 finished results with their duration,
and 597 consumed requests counted. Its output is compact (no indentation, no
empty or repeated field) and lists at most 50 live entries. Isolated and
flash work writes an append-only `sub_agent_trace` before pool submission and
a terminal update on every exit, including preflight failures.
`delegate_status` rebuilds state from those rows and merges it with the
process-local live registry, while `delegate_result` falls back to the durable
reply or trace when the in-memory finished ring is empty. The rows are selected
on clear-text metadata before any content is decoded and are memoised per
transcript segment against the file's inode, size and mtime
(`core/_conversation_store_delegate_rows.py`), so a call re-reads only the
segment being appended to, or one that was rewritten. Shared delegate rows are
cached compactly as routing metadata plus the row's byte offset, and a reply
row that ends the target's turn is flagged `terminal`; the reply
text is read back from disk only for the at most 100 finished results that a
call returns, and is empty if that row has moved. On a 439,000-row transcript
this took a call from about 16 s to 0.2 s after the first scan, for about
68 MB of retained rows. That first scan still decoded every delegate row of
the conversation once per server process: on an 8.5 GB transcript holding
2,098,734 of them, the first call after a restart ran past the MCP client's
read timeout (150 s, 2026-11-20). Three things now bound it:

- A line holding none of `agent_delegate`, `trace_update` or
  `sub_agent_trace` is skipped without being JSON-decoded.
- A caller's state depends only on its own rows (requests it sent, requests
  and replies addressed to it, traces it is the parent of, and trace
  updates), so each segment's rows are partitioned by caller and a call
  reads its caller's only.
- A run of the target's non-terminal reply rows for one task (its tool calls
  and intermediate messages, 1.97 M of those rows) changes the caller's state
  exactly as its last row does, and is kept as that row while times do not
  go backwards. A unit test replays generated multi-agent transcripts both
  ways and requires identical state for every caller.

On that transcript this leaves 362,692 rows in all, 248,519 for the busiest
caller and about 15,000 for most, in 93 MB of sidecars. The first call after
a restart took 4.3 s instead of 112 s for the busiest caller, and 0.08 s
instead of 10.6 s for a typical one, with identical state. The partition of
every sealed segment is persisted in
`transcript/delegate_rows/{segment}.jsonl`, keyed on the segment's device,
inode and size like the `msg_ids` sidecars, one line per
caller decoded only when that caller asks: after a server restart only the
tail segment, and segments without a valid sidecar, are scanned. A sidecar
holds the same clear-text routing metadata and offsets as the memo, and trace
rows still encoded as on disk; they are decoded and stripped of secrets on
load.
The complete transcript is never loaded into memory.
Consequently an LLM context compaction or provider-session restart
does not lose an acknowledged asynchronous delegate or its completed result,
and merging runtime state never launches the task a second time.

Workflow Agents always use this shared delegate transport. If a caller requests
`isolated`, `last:N`, `summary:N`, `full`, or another non-shared context for a
target whose canonical conversation configuration has `runtime_kind:
"workflow"`, `delegate` coerces the effective mode to `shared` before
cross-conversation validation, live preemption, or sub-agent spawning. The tool
result reports `mode: "shared"`, preserves the requested value in
`requested_context`, sets `context_coerced: true`, and gives
`coercion_reason: "workflow_runtime_requires_shared"`. A Workflow Agent is
therefore never sent to `SubAgentExecutor` merely because the caller selected an
LLM-only context mode. LLM agents retain the requested context behavior.

Workflow ingress snapshots the complete delegate source in the durable run,
including caller and `task_id`, and restores it during recovery. Successful
terminal commit reverses that route as one private
`agent_delegate(kind="reply")` message, publishes the correlated terminal
event, then preempts or wakes the caller with the same stable message identity.
Repeating finalization does not persist or wake twice.

#### True isolated Workflow delegation

Supporting a genuinely isolated Workflow Agent is a separate runtime feature,
not a different context slice passed to `SubAgentExecutor`. It requires a
durable invocation record that owns both a child conversation identity and a
`WorkflowRun`, while preserving the parent caller, delegate `task_id`, authority
snapshot, and exact workflow resource reference. The child transcript policy
must define whether `last:N`, `summary:N`, and `full` are immutable copies or
references; copied context must not later absorb unrelated parent turns.

Interactive workflow tasks also need an explicit bridge. A child
`requestUserInput` must be presented in the parent conversation with the child
run and interaction identities, and the submitted answer must route back to the
child durable wait without becoming an ordinary parent-chat reply. Reload,
restart, duplicate submission, timeout, denial, and cancellation must preserve
the same checkpoint and authorization context.

Terminal delivery must commit the child result once, correlate it to the
original delegate `task_id`, wake or preempt the caller, and retain the result
for `delegate_result` even if the caller is offline. `persist=false` can hide or
retire the child transcript only after terminal outbox delivery is acknowledged;
it must not delete recovery state early. Force stop, parent deletion, retention,
usage and budget aggregation, attachments, and orphan reconciliation need
explicit parent-child cascade rules.

The implementation boundary should therefore be a runtime-aware delegate
invocation coordinator: LLM targets continue to use `SubAgentExecutor`, shared
Workflow targets use the conversation-bound runtime, and isolated Workflow
targets create the durable child invocation described above. Until that
coordinator and its recovery tests exist, coercion to shared is the fail-safe
public contract.

Interactive providers may report each internal delegate turn with text, tool
calls, and an optional thinking payload. The sub-agent loop accepts both the
two-argument and three-argument callback forms; the callback only advances the
live iteration counter and never exposes the thinking payload as answer text.

### Agent Selection

The user can:
- Send a message to a specific agent: `/agent msg grok "What do you think?"`
- Use `target_agent` in the request body to route a single message.
- Switch the active agent for subsequent messages.
- Give agents nicknames for friendlier interaction.

### Agent Name Resolution

Agent names go through a resolution pipeline:
1. Check the nickname map (reverse lookup: nickname -> real name).
2. Check nickname map keys (case-insensitive match).
3. Return the original name if no mapping found.

---

## 6. Plan System

Plans are structured multi-step tasks with orchestrated execution. They are stored as individual JSON files via `PlanStore`.

### Lifecycle

```
create_plan          User or agent creates a plan
    |
    v
pending_approval     Plan is shown to the user for review
    |
    v
approve_plan         User approves (or the plan auto-approves if agents are assigned)
    |
    v
in_progress          Orchestrator drives step-by-step execution
    |
    v
completed            All steps done/skipped
```

### Plan Structure

```json
{
  "id": "p_abc12345",
  "title": "Refactor authentication module",
  "status": "in_progress",
  "created_by": "claude",
  "assigned_to": ["claude"],
  "steps": [
    {
      "index": 1,
      "description": "Audit current auth code",
      "status": "done",
      "assigned_to": "claude",
      "verifier": "",
      "note": "Found 3 issues"
    },
    {
      "index": 2,
      "description": "Implement fixes",
      "status": "in_progress",
      "assigned_to": "claude",
      "note": ""
    }
  ]
}
```

**Step statuses**: `pending`, `in_progress`, `done`, `skipped`, `error`, `pending_verification`.

### Orchestrator

The orchestrator (`orchestrate_next_step`) is NOT an LLM call -- it is pure logic:

1. Find the first pending (non-paused) step.
2. Validate the assigned agent exists.
3. Mark the step as `in_progress`.
4. Send a user message to the agent: `"Execute step N/total: description"` with instructions to call `update_plan` when done.
5. Schedule the agent via `PollScheduler`.

When the agent calls `update_plan(status="done")`:
1. The step is marked as done (or `pending_verification` if a verifier is assigned).
2. The agent is **force-stopped** -- it must not continue to other steps.
3. The orchestrator is called again for the next step.

### Plan Tools

| Tool | Description |
|------|-------------|
| `create_plan` | Create a plan with title and steps. Requires user approval. |
| `update_plan` | Mark steps as done or error. Agents can only update the current in_progress step. |
| `approve_plan` | User approves the plan (also available from UI). |
| `assign_plan` | Assign agents to plan steps. |
| `cancel_plan` | Cancel a plan. |
| `delete_plan` | Delete a plan. |
| `verify_plan_step` | Verify a completed step (when a verifier agent is assigned). |
| `EnterPlanMode` | Enable plan-mode for the current conversation. While active, agent_context appends a directive forcing `create_plan` before any other tool. Pawflow replacement for the Claude Code built-in. |
| `ExitPlanMode` | Disable plan-mode for the current conversation and return to normal operation. Pawflow replacement for the Claude Code built-in. |

### Force Stop

When a step completes, the executing agent is force-stopped to prevent it from running ahead. This is done by:
1. Bumping the conversation generation counter (agent loop detects staleness).
2. Setting the interrupt flag.
3. Killing any CLI provider subprocess or live app-server container if applicable.
4. Clearing the stopped agent's pending queue, pending PollScheduler wakeups, and cancel checkpoint so force stop cannot replay queued work or relaunch the agent.
5. Recording the stop cutoff. A later manual compaction may resume only a turn
   whose runtime marker started after that cutoff; a stale worker marker from
   the stopped turn can never schedule `compact_resume`.

---

## 7. Sub-tasks and BTW

### BTW (Side-Channel Queries)

BTW ("by the way") is a lightweight side-channel: the user asks a quick question while the agent is busy working. It does NOT interrupt the running task.

How it works:
1. A separate LLM call is made with a lightweight context (system prompt + last 6 messages, truncated to 200 chars each).
2. No tools are available -- the response is a single text answer.
3. The response is streamed via SSE events (`btw_thinking`, `btw_token`, `btw_done`).
4. The Q&A is persisted in the conversation history with a `btw: true` flag.
5. For Claude Code providers, a transient sub-conversation is created and destroyed after the call.

### Broadcast

`/btw @ALL "question"` sends the question to every defined agent in parallel. Each response is published as an SSE event. A per-client lock serializes concurrent BTW calls to the same CC provider.

### Task Sub-conversations

Tasks (`assign_task`, `complete_task`, `verify_task`) run in isolated sub-conversations with the format `{conversation_id}::task::{task_id}`. These have their own message store and context, allowing an agent to work on a background task without polluting the main conversation. A newly assigned or resumed task wakes immediately; subsequent runs auto-reschedule with the configured interval and support error backoff.

---

## 8. Actions

Actions are server-side command handlers organized into modules under `tasks/ai/actions/`. They handle slash commands and UI interactions.

| Module | Actions |
|--------|---------|
| **plans.py** | `get_plans`, `get_plan`, `create_plan_user`, `approve_plan`, `reject_plan`, `cancel_plan`, `delete_plan`, `update_plan_step`, `assign_plan_step`, `pause_step`, `resume_step`. Orchestrator logic for step-by-step execution. |
| **conversation.py** | `list_conversations`, conversation management, agent switching. |
| **memory_prompts.py** | `list_memories`, memory browsing and management. |
| **context_ops.py** | Context viewing and editing, Claude Code session management, `/compact` command. |
| **tools_exec.py** | `exec_inline` -- execute shell commands on relay (`!cmd` shortcut). |
| **agent_resource.py** | `set_agent_nickname`, agent resource management. |
| **cancel_interrupt.py** | `cancel` -- stop a running agent, with generation bump and subprocess kill. |
| **command_dispatch.py** | Unified `/command` parser -- the single source of truth for all slash commands (webchat, VS Code, CLI all use it). |
| **files_fs.py** | `list_conv_files`, file management for conversations. |
| **media.py** | `list_image_services`, image/video/audio generation service discovery. |
| **misc.py** | `model` override, theme, effort, fast mode, plan mode, fork, doctor. |
| **secrets_variables.py** | `add_secret`, secret and variable management. |
| **service_flow.py** | Service and flow management commands. |
| **usage.py** | `cost` / `get_cost` / `get_usage` -- token usage and cost from the persistent usage ledger (`core/usage_ledger.py`); `usage_summary` / `usage_timeseries` / `usage_top` / `usage_export` -- filtered ledger queries (period, agent, service, channel; admin can query all users). |
| **scheduling.py** | Task scheduling, agent thread management, kill running task agents. |
| **account_linking.py** | `link_account` -- cross-platform identity linking (Telegram, Discord, etc.). |

---

## 9. Tool Wiring

Tools are configured per-request in `_configure_tool_handlers()`. Every tool handler receives the runtime context it needs:

### Configuration Parameters

Each handler type receives different parameters:

- **Filesystem tools** (`BaseFsHandler`): `user_id`, `conversation_id`, relay service (resolved from conversation bindings, with per-agent scope), available filesystem services list.
- **Memory tools** (`RememberHandler`, `RecallHandler`, etc.): `user_id`, `agent_name`, `conversation_id`, optional memory LLM client for relevance filtering.
- **Plan tools** (`CreatePlanHandler`, `UpdatePlanHandler`, etc.): `conversation_id`, `agent_name`, `user_id`.
- **Image/video/audio generation**: `base_url`, `user_id`, service resolver for per-agent routing.
- **Sub-agent delegation** (`SpawnAgentsHandler`): LLM client, client resolver, SSE event callback, available agent names list, source agent identity.
- **Script execution** (`ExecuteScriptHandler`): `base_url`, filesystem service resolver for `fs://` URLs.
- **Identity tools** (`LinkIdentityHandler`): `user_id`.
- **Knowledge graph and diary**: `user_id`, `agent_name`, `conversation_id`.
- **Project graph and project wiki**: `user_id`, `agent_name`, `conversation_id`, and the active relay filesystem service; persistent state is keyed by user and relay ID.

### Relay Resolution

For filesystem tools, the relay service is resolved in this order:
1. Per-agent relay binding for the conversation (`get_default(conversation_id, agent=agent_name)`).
2. Global relay bindings for the conversation.
3. Fallback: any filesystem service available to the user.

Agents can override the relay per call with `relay="<service-id>"`. The meta-tool layer maps this to the tool's native selector (`source`, `destination`, `filesystem`, or `service`) before validation and execution. Filesystem-backed tools also expose `local`: omitted/false runs in the relay Docker container; true forwards through the relay host helper and requires the relay to run with `--allow-local`.

### Meta-tools (Lazy Tools)

Instead of sending all tool schemas to the LLM (which can consume thousands of tokens), PawFlow uses two meta-tools:
- `get_tool_schema(tool_name=...)` -- Return one exact tool contract.
- `get_tool_schema(family=...)` -- Compare the tools actually available in
  one routing family. With no selector it lists available tools and families.
- `use_tool(tool_name, arguments_json)` -- The provider-facing execution contract. `arguments_json` is a JSON object string matching the target tool schema.

The permanent `## Tool selection` block and these family comparisons share
the declarative `TOOL_FAMILIES` registry. A family or route is omitted from the
prompt when the agent lacks the relevant tools; the prompt never teaches an
agent to call a tool filtered out by its permissions.

`UseToolHandler` still accepts legacy/internal `arguments` objects for compatibility, but the exposed schema deliberately avoids nested free-form objects because some OpenAI-compatible backends drop them and repeatedly call tools with `{}`.

**Envelope keys.** Models routinely put target-tool parameters next to
`arguments_json` instead of inside it (`use_tool(tool_name="bash",
arguments_json="{...}", local=true)`). A top-level key is merged only when the
target schema declares it and the canonical arguments object does not already
contain it. Thus misplaced parameters still reach the target, while
`arguments_json` always wins when both locations provide the same key. A key
the target schema does not declare is rejected loudly rather than silently
dropped, because dropping `local=true` ran the tool on the wrong surface with
no error.

One category is exempt: keys that narrate the *call* rather than the target's
input — `description`, `explanation`, `reasoning`, `thought`
(`_NARRATIVE_ENVELOPE_KEYS`). `bash` declares `description`, so models learn to
attach it everywhere; treating it as a target argument made `read` and every
other tool answer `unknown argument(s) ['description']` for calls that used to
run. Like every envelope key, a narrative key is merged only when the target
tool declares it and the inner object omitted it. Unlike a genuinely unknown
parameter, undeclared narration is ignored rather than rejected.

This reduces the constant token overhead from ~7000 tokens to ~200 tokens, making it practical for smaller context LLMs.

#### What the user sees

The meta-tools are a transport, not a display: every tool call the model makes
gets its own row, under the name of the tool that actually ran. `use_tool` and
`get_tool_schema` wrappers are unwrapped on both the live SSE path
(`tasks/ai/_alc_closures1.py`) and the reload path
(`tasks/ai/agent_serialization.py`), so the wrapper name never reaches the
chat — and no call is hidden. `get_tool_schema` used to be filtered out of
both: the call row vanished and its result row lost its name, leaving an
anonymous output attached to nothing.

### Tool Metrics

`ToolRegistry` records process-local metrics for every dispatch, including unknown
or blocked tools: call count, successes, errors, total duration, average/min/max
and last duration, last status, last timestamp, and the latest error text. Returned
`Error:` tool results are counted as metric errors even when no Python exception is
raised. Sub-agent tool execution also goes through the registry so it is counted
with normal agent, `/call`, and MCP bridge executions. `/tool-metrics` exposes the
process-local snapshot for operators. These counters are intentionally in-memory
operational metrics; they do not alter conversation history or tool results.

### Tool Result Size Limit

Tool results are capped at `tool_result_max_chars` (default: 50,000 chars), configurable per LLM service or agent. This prevents a single large tool result from blowing up the context.

### Long-running Command Watch (`Monitor`)

Pawflow replacement for the Claude Code built-in `Monitor`. Runs a relay bash command and returns early on the first of: command exit, regex pattern matched `limit` lines, or `timeout_ms` elapsed (capped at 10 minutes). Use it instead of polling via `ScheduleWakeup` when you need to react as soon as a marker appears in the output (`FAILED`, `listening on port`, etc.). For watches longer than 10 minutes, use `bash(run_in_background=true)` plus output-file polling — `Monitor` is intentionally bounded so it never holds a turn open indefinitely.

---

## 10. Streaming

PawFlow uses Server-Sent Events (SSE) for real-time communication between the agent and the client.

Interactive-session ownership changes are internal control flow. When a newer
consumer supersedes an older one, the obsolete worker exits through
`AgentSuperseded` without publishing `error_event`, `cancelled`, or `done`.
Active-turn cleanup is owner-conditional, and browser terminal handlers compare
`turn_id` with the currently displayed interaction before changing streams,
status, or the Active Agents panel. A late terminal from an older generation can
therefore never erase or repaint its successor.

### Execution Flow

1. `_execute_streaming()` receives the HTTP request.
2. It immediately returns an ACK response: `{"status": "accepted", "conversation_id": "..."}`.
3. A background thread is spawned to run `_prepare_agent_context()` + `_run_agent_loop()`.
4. All events are published via `ConversationEventBus`.

### SSE Event Types

| Event | Description |
|-------|-------------|
| `thinking` | Agent is starting to process (includes `agent_name`). |
| `token` | A token of the response (streamed incrementally). **Must carry a non-empty `msg_id`** — see below; `publish_event` raises `ValueError` otherwise. |
| `tool_start` | Agent is calling a tool (name + arguments). |
| `tool_result` | Tool execution completed (result summary). |
| `done` | Agent turn is complete. Includes response, model, tokens_in/out, tools_called, duration_ms. |
| `error_event` | An error occurred. Carries `message` and `agent_name`; the agent emitter also sends the agent `source` (name + `llm_service`). The webchat renders the error bubble with that "agent via service" badge, or with the bare `agent_name` when no source is sent, so a failure is attributable when several agents run. |
| `message_queued` | A new message was queued because the agent is busy. |
| `btw_thinking` | BTW side-channel query started. |
| `btw_token` | BTW response token. |
| `btw_done` | BTW response complete. |
| `plan_created` | A new plan was created. |
| `plan_updated` | Plan status or step status changed. |
| `thought_scheduled` | Random thought scheduled for later. |
| `title_generated` | Conversation title was auto-generated. |

#### Why `token` requires a `msg_id`

The client accumulates `token` text into a streaming bubble, and that bubble
is reconciled against the transcript by `msg_id`. Without an id the bubble is
anonymous: the turn-ending event is then the only thing that can pair it with
the line persisted by `ConversationWriter`, and if that event is lost, gap
reconciliation after a reconnect renders the stored message next to the bubble
already on screen — the same answer, twice. `ConversationEventBus.publish_event`
therefore refuses an untagged `token`. The cost of a refusal is the live
preview only; the message itself still reaches the client through the
persisted `new_message` event.

#### Who emits `token`

`StreamEmitter.get_token_callback` — the callback every provider already
feeds, so the answer appears while it is written whatever is behind it. The
granularity is the provider's, not a setting: the API providers (anthropic,
openai, openai-responses, gemini, codex-app-server) deliver real deltas, while
the CLI ones deliver whole blocks (Claude Code 1.0+ sends complete `assistant`
events, with no `content_block_delta` to forward). Progressive either way,
word-by-word only for the first group.

The id it publishes is `_current_msg_id` — the same one `_alc_append` stamps
on the durable message, which is what lets the client replace its preview
instead of showing the answer twice. `_alc_append` rotates that id at every
persisted block, so one turn can carry several: the client starts a new bubble
when the id changes, or the blocks would merge live and split apart again on
reload.

The first iteration of a silent poll (`poll_silent`) omits token previews.
The scheduler starts a turn for a due reminder or queued work. A poll without
a wake reason returns before preparing an agent context. Due reminders ask the
agent to act and report new findings, completed work, or blockers. A standalone
echo of the retired check-in response is dropped before assistant text is
written to history.

#### `message_meta` is an update, not an announcement

The client looks the message up by `msg_id` and **replaces** its meta line.
That matters for turns whose numbers are not known when the text is written —
a captured tmux turn (see `CLAUDE_CODE_INTERACTIVE.md`) persists its answer as
it arrives and only learns the model and the token counts when the coordinator
returns, so it sends `message_meta` then to complete what it already wrote.
A meta line left half-empty is worse than absent: it reads as a turn that cost
nothing.

### Queue Behavior

Messages reaching an agent that is already running follow the same rules for
every LLM service, API or CLI:

| Message | Delivery |
|---|---|
| user | at once, WITH interrupt: every tool call the agent has in flight (relay commands included) is cancelled, then the message is submitted |
| user via `/nimsg` (`"no_interrupt": true`) | at once, without interrupt |
| delegate, delegate result | at once, without interrupt |
| system: due wake-up, background tool result | at once, without interrupt |

- Each submission carries one message; several are submitted one after the
  other in arrival order. An API agent receives the messages pending at its
  next model call as distinct messages, in order.
- Nothing waits for the end of the turn. A live CLI (Claude Code, Codex
  interactive) gets the message pasted at once (`tasks/ai/_live_submit.py`,
  `send_queued_message`); a paste the CLI does not accept is retried after 2 s
  and 5 s before the queue takes over. An agent trigger of another mode is
  submitted without interrupt instead of waiting; only an `external_request`
  turn, whose context belongs to an external caller, is never entered.
- Before every submission the compaction threshold is checked
  (`tasks/ai/_delivery_limits.py`): a message that would cross it is not
  pasted, the running turn compacts (interrupting and restarting the CLI on the
  compacted context) and the message is delivered after.
- When the messages a CLI accepted but its model has not read exceed 10 % of
  the agent's context and the oldest has waited more than 60 s, a tool call is
  blocking them: the agent's running tool calls are cancelled, so the CLI
  reaches its next step and reads them.
- Whether a pasted message was read is proven from the CLI's own session
  journal (see `docs/CLAUDE_CODE_INTERACTIVE.md`), never assumed.
- A user message the live CLI accepted, with or without interrupt, also
  leaves a `preempt_rescue` copy in the `PendingQueue`, and marks the turn as
  preempted (`_had_preempts_this_turn`). The turn's final drain retires the
  copy when the provider turn completed; it replays it as a new turn only when
  no preempt was recorded. Inbox notices pasted through `send_queued_message`
  have no rescue copy and leave the flag alone.

`schedule_continuation` wake-ups are agent-qualified one-shot handoffs. When a
continuation or explicit scheduled reminder becomes due during its target's turn,
the poller persists it once and places it in that agent's pending queue. The active
turn must receive its plan; activity alone does not satisfy the reminder. A wake
arriving after final drain is rescued when the worker becomes idle. External MCP
agents use their runtime router. Failed delivery retains the original schedule
for retry. Before routing or writing, delivery atomically claims only due entries
that remain valid after preparation, including history loading for idle agents.
Cancellation succeeds while an entry is waiting. Once delivery has started,
one-shot cancellation returns false; it cannot promise to retract an in-flight
message. Cancellation or replacement still prevents a failed delivery from
retrying. Replacing a schedule after this boundary schedules new work without
retracting the delivery already started. No scheduler or global activity lock
is held during delivery I/O. Force-stop cutoffs continue to fence pending messages.
A different active agent does not consume the target's continuation; the idle
target can start concurrently. Other due work remains deferred normally.

The same per-agent availability applies to queued-delivery wakes: the stable
`<cid>::pending::<agent>` key written by `wake_agent`, and the
`[pending] wake <agent>` / `[delegate_reply] queued result for <agent>` reasons
that survive a digest re-key. While agent A holds the conversation active, a
wake addressed to idle agent B starts B instead of being deferred every ten
seconds behind A; B's own queued messages and delegate results are no longer
starved by A's long turn. A wake whose target is itself still active keeps its
own key and reason and retries later, so no duplicate turn starts. A wake with
no resolvable target (a plain `/schedule` recheck, or a digest-keyed retry
whose reason names no agent) is still deferred until the conversation is idle.
When wakes for several idle agents fall due in the same pass, one agent starts
and the others are re-queued for the next pass rather than being folded into
the first agent's wake. The poller prefixes an untagged reason with
`[scheduled:<agent>]` when it starts the wake, so the poll context and the
external-agent redirect resolve the intended agent instead of the
conversation's default one. This routing also applies when the conversation
is completely idle. A roster member whose name is eight hexadecimal characters
remains a valid target; an unregistered digest suffix stays a generic retry.

A due wake only checks that its conversation still exists before starting the
agent. The woken agent rebuilds its own context, so the poller never loads the
transcript: on a multi-agent conversation with a gigabyte-sized transcript that
load took about a minute per pass and delayed every queued delegate result
behind it.

Scheduled wakes use the same agent-qualified generation key as user turns and
active runtime markers (`conversation_id:agent_name`). The poller allocates that
generation only after resolving the target agent. A user message arriving while
the wake is preparing therefore sees the wake as the current owner and is
preempted or queued normally; it cannot start a second CCI consumer on the same
session.

A context operation (`/compact`, rebuild, restart-from) holds its context-op
lock for the agent, or for the whole conversation, for its full duration. It
takes that lock *before* cancelling the agent's turn and releasing its live CLI
session, and the poller defers every wake whose target is covered by a held
lock, continuations included, with their key and reason, retrying ten seconds
later. Cancelling a turn schedules a wake for its queued messages at once;
without this fence that wake started a turn during the compaction, and the
compaction's final cleanup deleted the CLI session directory the new turn was
spawning into (`cd: /cc_sessions/<cid>/<agent>: No such file or directory`).
A compaction that interrupted a running turn still resumes it itself through
`[compact_resume:<agent>]` once the lock is released.

---

## 11. Auto-triggers

Several behaviors run automatically after an agent turn completes.

### Auto-title Generation

After the first successful agent turn, if no title exists for the conversation and a `title_llm_service` is configured:
1. A background thread extracts the last ~1000 chars of context.
2. The title LLM generates a short title.
3. The title is published via SSE (`title_generated`) and stored in conversation extras.

### Auto-save Memories

Every ~15 user messages (configurable via `_AUTO_SAVE_INTERVAL`):
1. The system loads the most recent messages.
2. A summarizer LLM extracts memorable facts.
3. Extracted memories are saved to the `MemoryStore` for future recall.

This ensures important information is captured even if the user never explicitly asks the agent to remember something.

### Passive Memory Recall

`recall` and `semantic_recall` are tools: they fire only when the agent decides
to look, which requires it to already suspect that something relevant exists.
The memory digest is the opposite — top-N per category, identical whatever the
user just said.

`core/passive_recall.py` closes the gap. Each turn:

1. the block computed during the **previous** turn is injected (via the dynamic
   channel, so it costs nothing in prompt-cache terms);
2. the text the user just sent is embedded and matched against the memory store
   **in a daemon thread**, and the result is stored for the next turn.

One turn of latency is the price of never delaying a turn: a slow or missing
embedding provider degrades to "no passive memories", never to a stall. In a
conversation the delay is nearly free — the topic of turn N is almost always
still the topic of turn N+1.

Hits below `MIN_SCORE` (0.4) are dropped: with a small store something always
scores above zero, and an unrelated memory is worse than none. Memories already
quoted in the static digest are skipped. `passive_recall_limit` in
`global_parameters.json` (or `PAWFLOW_PASSIVE_RECALL_LIMIT`) caps the number of
entries; `0` disables the feature.

### Auto-poke

The plan orchestrator advances on one signal: the agent calling `update_plan`.
A turn that ends without it leaves the step `in_progress` and **nothing ever
wakes the agent again** — the plan stalls until a human notices. The common
failure is not a wrong answer, it is an early exit.

After a turn ends, `core/auto_poke.py` decides whether it left such a step
behind and hands the turn back with a message naming the two acceptable exits:
finish the step, or report the blocker. Delivery goes through the same
`deliver_agent_message()` the orchestrator uses, so the poke is an ordinary
persisted user message — visible in the transcript, auditable.

Guardrails:

- only a step this agent owns, `in_progress`, unpaused, on a plan that is
  itself running — never a plan awaiting approval, never `pending_verification`;
- at most `auto_poke_limit` consecutive pokes (default 2) per step; the counter
  resets as soon as the step or its note changes, so progress buys patience and
  a stuck agent is never poked forever;
- never after an error, an interruption or a force stop — a force stop is a
  decision, not a failure, and must never affect the next loop;
- never when messages are already queued: those wake the agent anyway.

`auto_poke_limit = 0` (or `PAWFLOW_AUTO_POKE_LIMIT=0`) disables it.

### Cross-agent read conflicts

Several agents in one conversation share the same relay, and therefore the same
files. Agent B reads `service.py`, reasons about it for a few turns, and
meanwhile agent A rewrites it. Nothing used to tell B: it kept editing against a
view that no longer existed, and the collision surfaced only as a failed
`old_string` match — or, worse, as a silently clobbered change.

`core/read_conflict.py` closes that hole using state the edit guard already
keeps. `core/handlers/_edit_guard.py` records, per agent, the hash of every file
that agent has read; `readers_of()` answers the question that matters when a
write lands: *which other agents have read this path, and does what they saw
still match what is on disk?* Every stale reader gets a pending notice, titled
**Files that changed under you**.

The mutation tools report through `BaseFsHandler._note_write()`: `write`,
`edit`, `apply_patch`, `batch_edit`, `find_replace` and `delete`, on both the
workdir and the relay path.

#### Two delivery channels

The notice reaches the agent by whichever of these comes first. `pending_block()`
clears on read, so exactly one of them ever delivers it — it can never arrive
twice.

1. **Mid-turn**, riding the last tool result of a batch (`_alc_iteration.py`).
   A long tool loop is exactly when the collision window is widest, so waiting
   for the next turn would be waiting through the dangerous part. The notice is
   appended *after* the `_wrap_tool_output` envelope via
   `AgentCoreMixin._attach_platform_note()`: that envelope marks content as
   untrusted external data, and burying a PawFlow-generated warning inside it
   would teach the agent to distrust our own warnings. The block is only taken
   when the batch has a result to carry it — taken with nowhere to put it, it
   would be dropped.
2. **Next turn**, through the dynamic-metadata channel at context build
   (`_agentctx_p3.py`), so it costs nothing in prompt-cache terms. This covers
   the turn that ended without tool calls.

Properties that keep it cheap and quiet:

- **Zero cost when alone.** A single-agent conversation has no other readers, so
  a write does one dict scan and stops. The common case pays nothing.
- **Silent when nothing changed.** When the writer already holds the new bytes
  they are hashed and compared: rewriting a file with identical content notifies
  nobody. The relay path, where fetching them back would cost a round trip,
  invalidates unconditionally — a successful edit there did change the content.
- **Cleared by a re-read.** `track_read()` drops the notice: an agent whose view
  is current again is told nothing. It is told once, not every turn — and by one
  channel only, since taking the block clears it.
- **Advisory, never blocking.** The notice asks the agent to re-read; it never
  refuses an operation. Identity is the canonical path without the filesystem
  service, so two agents on *different* relays holding the same absolute path
  would produce a spurious notice — the cost of that case is one wasted read.

State is bounded: `MAX_PATHS` (10) paths per agent, `MAX_TRACKED` (256) agents,
oldest evicted first. `clear_conversation()` and `clear_agent()` on the edit
guard drop the matching notices too.

### Auto-compact

Context compaction can run before or during agent turns when the selected LLM service sets `compact_threshold_pct`, or when a stateful provider reports its own compact boundary. See [Context Compaction](#context-compaction) for details.

### Auto-reschedule Tasks

Active tasks (sub-conversations) are automatically rescheduled after each turn:
- On success: rescheduled with normal delay.
- On error: rescheduled with exponential backoff (delay doubles each failure, capped at 5 minutes).
- The error counter resets on success.
- Tasks run without an implicit iteration limit. A positive user-configured
  `max_iterations` stops the task when reached; zero or omitted is unlimited.

### Random Thoughts

If enabled per-agent (`random_thought::agent_name` config), the agent is scheduled for spontaneous turns at random intervals between `min_interval` and `max_interval` seconds. After each random thought turn, the next one is automatically rescheduled.

### Pending Message Detection

After a turn completes, the system checks if there are unanswered user messages at the tail of the conversation. If found, a short-delay reschedule is triggered to process them. This handles edge cases where messages arrive during the brief window between loop iterations.
