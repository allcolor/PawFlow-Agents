# LLM egress through a relay

By default every LLM call leaves from the machine running the PawFlow server:
API providers call the vendor from the server process, and CLI providers
(Claude Code, Codex, Gemini, ...) run in Docker containers on the same host.
An LLM service can instead name an **egress relay**: all outbound connections
of that service are then opened by the relay, so they leave from the user's
own machine (its IP, its network, its VPN).

## Configuration (LLM service)

| Key | Default | Meaning |
|---|---|---|
| `egress_relay` | empty (off) | Relay id, or an expression such as `&#36;{conv.relay}` (the conversation's relay). |
| `egress_relay_local` | `true` | `true`: the connection is opened on the relay's **host** (host helper of a Docker relay, or the native relay process). `false`: from the relay container. |
| `egress_fallback` | `false` | `false`: if the relay cannot open the connection (disconnected, refused), the call **fails** with an explicit error. `true`: the connection goes out directly from the PawFlow server instead, and a warning is logged. |

Egress covers *all* of the service's traffic: inference, OAuth refresh,
telemetry, the CLI's own web fetches, and the upstream connection of the
interactive MITM proxies.

## How it works

```
CLI / MITM / provider --CONNECT host:443--> PawFlow listener (egress proxy)
    --relay WS: egress_open + CHANNEL_EGRESS frames--> relay worker
        --(host helper: egress_connect)--> host --TCP--> vendor
```

- **Proxy.** The main HTTP listener also answers plain-text forward-proxy
  requests: `CONNECT host:port` and absolute-form `GET http://...`
  (`services/llm_egress_proxy.py`). It is reachable on the same port as the
  UI, so no extra port has to be published. Only private source addresses are
  served.
- **Credential.** Clients use `http://pawflow:<token>@<host>:<port>` as
  `HTTPS_PROXY`/`HTTP_PROXY`. The token (`core/llm_egress.py`) is a stateless
  HMAC (domain `llm-egress-proxy` of the secrets master key) binding user,
  conversation, relay, host/container mode and fallback flag. It survives
  server restarts, which CLI containers also survive.
- **Relay link.** `egress_open {session_id, host, port, via_host}` opens the
  connection; bytes travel both ways as `CHANNEL_EGRESS` binary frames
  (`pawflow_relay/binary_channel.py`); `egress_close` ends it from either side
  (`pawflow_relay/_relay_egress.py`).
- **Host mode.** A Docker relay asks its host helper (`egress_connect`), which
  connects and then pipes raw bytes, like the host desktop tunnel. A Docker
  relay without a host helper refuses rather than egress from the container.
- **TLS and DNS.** TLS is end to end between the client and the vendor; the
  server and relay only pipe bytes. The target name is resolved where the
  socket is opened (the user's machine).

## Security

- Destinations must resolve to **public** addresses only. Egress reaches
  internet APIs; it never reaches the user's LAN or loopback (use relay URLs,
  `relay(s)://<relay>/<host>:<port>`, for local services).
- Container egress needs a relay started with `--allow-exec`; host egress
  needs `--allow-local`.
- The proxy refuses public source addresses (403) and invalid tokens (407).
- Tunnels run on the listener's long-lived dispatch pool, not the short API
  pool.

## Coverage

| Path | How it egresses |
|---|---|
| CLI containers: Claude Code (`-p`, interactive, `cc_mcp`), Codex (app-server, interactive, `codex_mcp`), Gemini, Antigravity (observer, `agy_mcp`, ACP), Cursor/Grok ACP, OpenCode | `HTTPS_PROXY`/`HTTP_PROXY` with `NO_PROXY` for PawFlow's own endpoints (`core.llm_egress.container_proxy_env`). |
| Hosted MCP clients (`hosted_*`, [Hosted MCP agents](HOSTED_MCP_AGENTS.md)) | Same container proxy environment for the client process; PawFlow's address stays in `NO_PROXY`, so the client's MCP bridge reaches PawFlow directly. |
| MITM proxies (`tools/cc_interactive_proxy.py`, `tools/ag_observer_proxy.py`) | Upstream via `PAWFLOW_EGRESS_PROXY` CONNECT (`tools/egress_connect.py`); the vendor host mapped to the in-container MITM stays in `NO_PROXY`; no DNS resolution on the server. |
| Generic `acp` command (runs on the PawFlow host) | Proxy environment on loopback. |
| API providers (`openai`, `openai-responses`, `azure-openai`, `copilot`, `omniroute`, `anthropic`, JSON helper) | `core.llm_egress.api_connection`: `http.client` CONNECT tunnel through the loopback proxy. Loopback/LAN targets (relay-proxy URLs, local endpoints) stay direct. |
| OAuth refresh done by PawFlow (Claude, Codex, Gemini pools, manual refresh) | Tunnel via `https_connection`; the refresh follows the egress of the service it names: the LLM service, or the credential pool's own `egress_*` fields when the pool is named directly. |

The egress setup is part of every session's launch identity: changing it
recreates interactive sessions, ACP processes and OpenCode runtimes instead of
reusing one launched with the old environment. A configured egress whose
relay expression cannot be resolved fails the launch or call.

Not covered: PawFlow's own non-LLM traffic (web search, fetch tool, media
services), the GitHub Copilot token exchange (`core/copilot_auth.py`), model
list discovery in the service editor, and the CLI containers' MCP bridge,
which talks to PawFlow directly.

## Status

Transport, every CLI provider, API providers, server-side OAuth refresh and
the service fields are implemented. Live validation on a real relay is
pending.
