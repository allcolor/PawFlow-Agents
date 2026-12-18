# PawFlow Deployment Guide

PawFlow supports three execution modes, auto-detected at startup:

| Mode | Detection | Container spawning | Communication |
|------|-----------|-------------------|---------------|
| `local` | No Docker available | None | Subprocess |
| `docker` | Docker socket available | `docker run` / `docker exec` | Subprocess + pipes |
| `sidecar` | K8s / ECS / container without docker.sock | None (pre-deployed) | WebSocket / network |

Override with `PAWFLOW_EXEC_MODE=local|docker|sidecar`.

## Operational Logs

Server startup keeps stdout/stderr logging for Docker and service managers, and
also mirrors the same records to rotating files under `data/runtime/logs`:

| File | Contents |
|------|----------|
| `server.log` | All server log records at INFO and above. |
| `server.error.log` | ERROR and CRITICAL records only. |

The files rotate by size to avoid unbounded terminal-copy-sized logs. Defaults
are 25 MiB per segment with 10 retained backups (`server.log.1`,
`server.log.2`, ...). Configure with:

| Variable | Default | Description |
|----------|---------|-------------|
| `PAWFLOW_SERVER_LOG_DIR` | `data/runtime/logs` | Directory for server log files. |
| `PAWFLOW_SERVER_LOG_MAX_BYTES` | `26214400` | Maximum bytes per log segment before rollover. |
| `PAWFLOW_SERVER_LOG_BACKUP_COUNT` | `10` | Retained rotated `server.log` segments. |
| `PAWFLOW_SERVER_ERROR_LOG_BACKUP_COUNT` | same as main backup count | Retained rotated `server.error.log` segments. |

## Runtime JSONL Segments

Conversation transcripts and context files are stored as segmented JSONL under
`data/runtime/conversations`. Segments rotate by row count and by byte size so a
single hot append target does not grow into a large file on Windows/WSL mounts.

| Variable | Default | Description |
|----------|---------|-------------|
| `PAWFLOW_JSONL_SEGMENT_ROWS` | `5000` | Maximum rows per JSONL segment. |
| `PAWFLOW_JSONL_SEGMENT_BYTES` | `8388608` | Maximum bytes per JSONL segment before rollover. |

### Reading a transcript

A transcript is read a bounded window at a time, never as a whole. UI tail
pagination (`load_page`) reads backward, while `load_window_by_index` uses the
segment index's exact display-row counts to jump directly to the segment that
owns an absolute message index. Full-history operations such as filtered
counts, broad searches, and unresolved anchor lookup still stream bounded
windows, but retain only the page they return. There is no whole-transcript
loader: `ConversationStore` deliberately has no `load()`, and nothing ever
materializes a conversation in memory. Each need has a bounded reader -- a
tail (`load_page`, `load_transcript_tail_for_agent`, `load_shared_tail`), the
compacted context every agent receives (`load_compacted_shared_for_agent`),
one message (`find_message`), one index (`msg_id_at_display_index`), or a walk
in bounded windows (`iter_display_windows`) for exports, searches, statistics
and file cleanup. Exports are streamed to a temporary file and copied into
the FileStore in chunks (`FileStore.store_file`); `SegmentedJsonl`
`replace_dicts`/`replace_lines`/`rewrite` stage rows one by one and swap the
segment directory at the end, so encryption, truncation and rewrites hold one
row at a time. An agent's initial context is always its compacted context plus
the latest messages, never the conversation. A 13 GB conversation OOM-killed
the server when one gauge fell back to the whole transcript (2026-12-15).
Conversations reach
hundreds of thousands of messages and `read_history` is called in chains, so a
direct index reader whose cost tracks the conversation prefix instead of the
answer will take the server down under a handful of calls -- which is exactly
what it did.
Plaintext searches use ripgrep, standard grep, or a dependency-free bounded
scanner to select candidate segment files before the normal decoder and trace
composer run. Segment index version 2 stores exact display-row counts, so
absolute result indices and direct index windows do not require decoding
skipped prefixes; version-1 indexes are upgraded once with a lightweight
row-prefix scan. The index is a cache flushed every few rows, so a restart
loses the latest counts: the first count lookup per loaded index recounts
any segment whose file size differs from its recorded bytes.
Encrypted logs use the same non-plaintext row counts for
direct index windows, while search falls back to the exact windowed scan and
never persists plaintext search data.

## Updating

An update launched from the UI does what the installer does, in the same order:
pull, refresh host artifacts, restart, then **remove the PawFlow image tags
this install no longer uses**. That last step (`core/update_manager.py`,
`_image_cleanup_lines`) used to be missing from the UI path only, so an
instance that never updated from the command line accumulated every version it
had ever run, at a couple of gigabytes each.

What is never removed:

- any image referenced by a container, running or stopped -- read from the
  daemon, not assumed;
- the server image being installed;
- the configured relay images, which are normally referenced by no container
  between agent turns;
- anything outside the repositories PawFlow publishes (`PRUNABLE_REPOSITORIES`)
  -- a locally built or third-party image is never a candidate.

The cleanup runs last and tolerates its own failures: it costs disk space, and
must never turn a successful update into a failed one.

## Auto-detection logic

```
PAWFLOW_EXEC_MODE set?              -> use that value
KUBERNETES_SERVICE_HOST set?        -> sidecar (K8s pod)
ECS_CONTAINER_METADATA_URI set?     -> sidecar (AWS ECS task)
/.dockerenv exists?
  + /var/run/docker.sock exists?    -> docker (DinD)
  + no docker.sock                  -> sidecar (container, no daemon)
Docker available on host?           -> docker
Otherwise                           -> local
```

---

## 1. Local (bare metal / VM)

PawFlow runs directly on the host. No containers.

### Requirements
- Python 3.11+
- Claude CLI (`npm install -g @anthropic-ai/claude-code`) -- optional, for Claude Code providers
- Docker -- optional, for containerized exec

### Start

```bash
python cli.py start --host 0.0.0.0 --port PORT
```

### Claude Code

Both `claude-code-interactive` and `claude-code` are supported providers.
The latter uses the subprocess transport `claude -p --input-format stream-json`
(also called `cc -p`). Choose the transport and authentication appropriate to
the integration; the non-interactive transport is not deprecated.

### Filesystem relay
Runs natively -- no container. The relay process runs Python `fs_actions.py` directly.

---

## 2. Docker (host or Docker-in-Docker)

PawFlow runs on the host (or in a container with docker.sock mounted) and spawns child containers.

For a public VPS behind Caddy, expose only Caddy on `80/tcp` and `443/tcp`, keep
the PawFlow application port private, and proxy to the local PawFlow HTTPS
endpoint. See [Public HTTPS with Caddy](docker.md#public-https-with-caddy) for a
Caddyfile example and UFW rules.

When PawFlow opens code-server through a relay, code-server remains mounted at
`/` upstream and PawFlow strips the public `/code/<session>/<token>/` prefix in
the reverse proxy. code-server does not expose a `--base-path` flag; only
`--abs-proxy-base-path` is passed so `/absproxy/<port>` preview links are
generated under the same public `/code/...` route.

### Requirements
- Docker installed and running
- User in `docker` group (Linux): `sudo usermod -aG docker $USER`

### 2a. PawFlow on host, containers for isolation

```bash
# Build images
bash docker/claude-code/build.sh   # pawflow-claude-code:latest
bash docker/relay-dev/build.sh     # pawflow-relay-dev:latest

# Start PawFlow
python cli.py start --host 0.0.0.0 --port PORT
```

Enable containerization per service in the admin panel:
- `containerize: true`
- `docker_image: pawflow-claude-code:latest`

### 2b. PawFlow in Docker (DinD)

PawFlow itself runs in a container, with docker.sock mounted to spawn children.

```bash
docker run -d \
  --name pawflow \
  -p PORT:PORT \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /path/to/data:/workspace/data \
  -e PAWFLOW_HOST_WORKDIR=/path/to/data \
  -e PAWFLOW_WORKDIR=/workspace/data \
  pawflow:latest
```

**Critical environment variables for DinD:**

| Variable | Required | Description |
|----------|----------|-------------|
| `PAWFLOW_HOST_APP_DIR` | Yes (server Docker with host docker.sock) | The host checkout path that maps to PawFlow's application tree. Used for CLI MCP bridge bind mounts. |
| `PAWFLOW_APP_DIR` | No (default: `/app`) | The PawFlow application path inside the server container. |
| `PAWFLOW_HOST_DATA_DIR` | Yes (server Docker with host docker.sock) | The host data path that maps to `PAWFLOW_DATA_DIR`. Used for CLI session and runtime-data mounts. |
| `PAWFLOW_DATA_DIR` | No (default: `/app/data`) | The data path inside the PawFlow server container. |
| `PAWFLOW_HOST_WORKDIR` | Yes (DinD) | The **host** path that maps to the PawFlow container's workdir. Used for child container volume mounts. |
| `PAWFLOW_WORKDIR` | No (default: `/workspace`) | The path inside the PawFlow container where the workdir is mounted. |

**Why:** When PawFlow spawns a child container (Claude Code, Codex, Gemini, relay), it passes host bind mounts to Docker. In DinD, PawFlow sees paths such as `/app/tools/mcp_bridge.py` and `/app/data/runtime`, but the Docker daemon running on the host needs the actual host paths. The `PAWFLOW_HOST_*` variables enable this translation.

### Volume mount translation example

```
PawFlow container sees: /workspace/data/claude_sessions/abc/
Host path needed:       /path/to/data/claude_sessions/abc/

PAWFLOW_HOST_WORKDIR=/path/to/data
PAWFLOW_WORKDIR=/workspace/data

Translation: /workspace/data/claude_sessions/abc/
           -> relpath from /workspace/data = claude_sessions/abc/
           -> join with /path/to/data = /path/to/data/claude_sessions/abc/
```

### Docker images

| Image | Size | Contents |
|-------|------|----------|
| `pawflow-claude-code:latest` | ~500MB | Node.js 22, Claude, Codex, Gemini, and Antigravity (`agy`) CLIs, Python 3, MCP bridge, Git |
| `pawflow-relay-dev:latest` | large | Python, Node, Rust, Go, C/C++, Java, Ruby, PHP, Perl, Lua, desktop automation, Chromium, GIMP/Inkscape, network tools |
| `python:3.12-slim` | ~150MB | Python only |
| `node:22-slim` | ~200MB | Node.js + npm |

The PawFlow server image does not inherit SQLite implicitly from the floating
Python base image. It builds SQLite 3.53.4 from the official 2026 autoconf
archive after verifying SQLite's published SHA3-256, installs the shared
library, and proves that Python links to that exact version with FTS5 enabled.
The container entrypoint repeats a minimum-version check on every start and
refuses to run below SQLite 3.51.3. This floor excludes the WAL-reset bug fixed
in 3.51.3 while retaining the FTS5 support required by conversation search.
Source or wheel deployments outside the server image inherit SQLite from their
Python interpreter. A source checkout can run
`python scripts/check-sqlite-runtime.py runtime --minimum 3.51.3`; an installed
wheel should verify `sqlite3.sqlite_version` directly and must report at least
3.51.3 before PawFlow is started.

Interactive Claude Code and Antigravity containers need a private mount namespace
for the per-user `/cc_sessions` bind. PawFlow starts those containers as root
with `SYS_ADMIN` so `unshare` and `mount --bind` are available inside the
provider container. The default seccomp profile stays in place: it already
allows `unshare`/`mount` when `CAP_SYS_ADMIN` is granted (the blocker is
AppArmor's `docker-default` profile, which denies the mount syscall family
even with the capability). For AppArmor the pools resolve a profile once per
server process: if the `pawflow-mount` profile is loaded on the host, pool
containers are confined by it — it allows only the per-user session-slot bind
(`/cc_sessions_host/** -> /cc_sessions/`) and keeps every other mount,
including root propagation changes, denied; otherwise they fall back to
`apparmor:unconfined` (previous behaviour). `scripts/install-pawflow.sh`
installs and loads both PawFlow profiles automatically on Linux hosts with
AppArmor (skip with `--skip-apparmor`); to load manually: `sudo install -m
644 docker/apparmor/pawflow-mount /etc/apparmor.d/ && sudo apparmor_parser
-r -W /etc/apparmor.d/pawflow-mount`, validate with
`scripts/test_apparmor_profile.sh`, then restart PawFlow so new pool
containers pick it up. `scripts/doctor-pawflow.sh` reports whether the
profiles are loaded. `PAWFLOW_APPARMOR_PROFILE` overrides the detection
with a verbatim profile name.

Both profiles must let the container **receive** signals from unconfined
peers (`signal (receive) peer=unconfined,`, as `docker-default` does): runc,
containerd and dockerd are unconfined, so without that rule the kernel denies
them SIGTERM and SIGKILL. The symptom is not a refusal but a delay — docker
waits out its full 10s kill window, then kills through the cgroup — measured
at 10.2s per `docker rm -f` against 0.16s with `docker-default`. That delay
pushed pool-container removal past its timeout under load and leaked live CLI
containers (the webchat then answered "No live interactive tmux session").
A host still running the older profiles keeps the 10s stop; reload them
(`sudo apparmor_parser -r -W /etc/apparmor.d/pawflow-mount`) after upgrading.
Treat
those containers as privileged runtime surfaces: credentials are scoped per
user/conversation/service, and workloads should remain isolated to the generated
session directory.

The **relay** container creates FUSE mounts (the combined server-fs at
`/tmp/pf_combined_fs`; rclone remote mounts under `/remote`) that
`docker-default` blocks. The `docker/apparmor/pawflow-relay` profile keeps
the docker-default `/proc`+`/sys` hardening and allows only `fuse`/`fuse.*`
mounts under those two roots — performed by setuid `fusermount3`, which the
profile forces to inherit (`ix`) so its `mount(2)` is mediated — while
denying arbitrary binds and propagation changes. The relay runs arbitrary
dev tooling, so `file`/`capability` stay broad: the win over unconfined is
mount mediation plus proc/sys hardening. Both relay launchers
(`pawflow_relay/thread.py` for user-side relays, `core/server_relay_manager.py`
for server-spawned relays) resolve the profile once per process like the
pools: `pawflow-relay` when loaded on the Docker host, `apparmor:unconfined`
fallback otherwise. `PAWFLOW_RELAY_APPARMOR_PROFILE` overrides the detection
(set it to `unconfined` to force the old behaviour). The installer loads
this profile together with `pawflow-mount` (see above); after a manual load
(`sudo install -m 644 docker/apparmor/pawflow-relay /etc/apparmor.d/ &&
sudo apparmor_parser -r -W /etc/apparmor.d/pawflow-relay`), validate with
`scripts/test_apparmor_relay_profile.sh`, restart the relay, and confirm
`[FSRelay] combined-fs mounted` in its log. The compose `relay` service
stays on `unconfined` (compose can't probe) — switch its `security_opt`
manually once the profile is loaded.

Build:
```bash
bash docker/claude-code/build.sh
bash docker/relay-dev/build.sh
```

---

## 3. Sidecar (Kubernetes / AWS ECS / Azure ACI)

PawFlow runs as one container in a pod/task. Claude Code and relays run as **sidecar containers** in the same pod/task. Communication is via network (WebSocket), not Docker spawning.

### Requirements
- Shared volume between containers (PVC in K8s, EFS/bind in ECS)
- Network connectivity between containers (localhost in same pod, or service DNS)

### Environment variables

| Variable | Set on | Description |
|----------|--------|-------------|
| `PAWFLOW_EXEC_MODE` | PawFlow | Set to `sidecar` (auto-detected in K8s/ECS) |
| `PAWFLOW_CLAUDE_SIDECAR_URL` | PawFlow | WebSocket URL of Claude Code sidecar (e.g., `ws://localhost:9092`) |
| `PAWFLOW_TOOL_RELAY_URL` | Claude Code sidecar | Tool relay WebSocket URL on the main PawFlow listener (e.g., `ws://pawflow:PORT/ws/tools/_tool_relay`) |
| `PAWFLOW_TOOL_RELAY_TOKEN` | Claude Code sidecar | Auth token for tool relay |
| `PAWFLOW_RELAY_TOKEN` | Relay sidecar | Relay auth token. Pass it in the environment, not as `--token`: a command-line argument shows in `ps`. The relay removes it from its environment at startup, so the commands it runs do not inherit it. |

### 3a. Kubernetes (EKS / GKE / AKS)

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: pawflow
spec:
  template:
    spec:
      containers:
        - name: pawflow
          image: pawflow:latest
          ports:
            - containerPort: PORT
          env:
            - name: PAWFLOW_EXEC_MODE
              value: sidecar
            - name: PAWFLOW_CLAUDE_SIDECAR_URL
              value: ws://localhost:9092
          volumeMounts:
            - name: shared-data
              mountPath: /workspace/data

        - name: claude-code
          image: pawflow-claude-code:latest
          command: ["python3", "/opt/pawflow/claude_sidecar.py"]
          ports:
            - containerPort: 9092
          env:
            - name: PAWFLOW_TOOL_RELAY_URL
              value: ws://localhost:PORT/ws/tools/_tool_relay
            - name: PAWFLOW_TOOL_RELAY_TOKEN
              valueFrom:
                secretKeyRef:
                  name: pawflow-secrets
                  key: tool-relay-token
          volumeMounts:
            - name: shared-data
              mountPath: /workspace/data

        - name: relay
          image: pawflow-relay-dev:latest
          command:
            - python3
            - /opt/pawflow/pawflow_relay.py
            - --server
            - ws://localhost:PORT/ws/relay
            - --relay-id
            - relay-sidecar
            - --dir
            - /workspace
            - --allow-exec
          env:
            - name: PAWFLOW_RELAY_TOKEN
              valueFrom:
                secretKeyRef:
                  name: pawflow-secrets
                  key: relay-token
          volumeMounts:
            - name: shared-data
              mountPath: /workspace

      volumes:
        - name: shared-data
          persistentVolumeClaim:
            claimName: pawflow-data
```

### 3b. AWS ECS

```json
{
  "family": "pawflow",
  "containerDefinitions": [
    {
      "name": "pawflow",
      "image": "pawflow:latest",
      "portMappings": [{"containerPort": PORT}],
      "environment": [
        {"name": "PAWFLOW_EXEC_MODE", "value": "sidecar"},
        {"name": "PAWFLOW_CLAUDE_SIDECAR_URL", "value": "ws://localhost:9092"}
      ],
      "mountPoints": [{"sourceVolume": "shared-data", "containerPath": "/workspace/data"}]
    },
    {
      "name": "claude-code",
      "image": "pawflow-claude-code:latest",
      "command": ["python3", "/opt/pawflow/claude_sidecar.py"],
      "environment": [
        {"name": "PAWFLOW_TOOL_RELAY_URL", "value": "ws://localhost:PORT/ws/tools/_tool_relay"}
      ],
      "mountPoints": [{"sourceVolume": "shared-data", "containerPath": "/workspace/data"}]
    },
    {
      "name": "relay",
      "image": "pawflow-relay-dev:latest",
      "command": ["python3", "/opt/pawflow/pawflow_relay.py",
                   "--server", "ws://localhost:PORT/ws/relay",
                   "--dir", "/workspace", "--allow-exec"],
      "mountPoints": [{"sourceVolume": "shared-data", "containerPath": "/workspace"}]
    }
  ],
  "volumes": [{"name": "shared-data", "host": {}}]
}
```

### 3c. Docker Compose

```yaml
services:
  pawflow:
    image: pawflow:latest
    ports:
      - "PORT:PORT"
    environment:
      PAWFLOW_EXEC_MODE: sidecar
      PAWFLOW_CLAUDE_SIDECAR_URL: ws://claude-code:9092
    volumes:
      - pawflow-data:/workspace/data

  claude-code:
    image: pawflow-claude-code:latest
    entrypoint: ["python3", "/opt/pawflow/claude_sidecar.py"]
    environment:
      PAWFLOW_TOOL_RELAY_URL: ws://pawflow:PORT/ws/tools/_tool_relay
      PAWFLOW_TOOL_RELAY_TOKEN: ${TOOL_RELAY_TOKEN}
    volumes:
      - pawflow-data:/workspace/data

  relay:
    image: pawflow-relay-dev:latest
    entrypoint:
      - python3
      - /opt/pawflow/pawflow_relay.py
      - --server
      - ws://pawflow:PORT/ws/relay
      - --relay-id
      - relay-sidecar
      - --dir
      - /workspace
      - --allow-exec
    environment:
      PAWFLOW_RELAY_TOKEN: ${RELAY_TOKEN}
    volumes:
      - workspace:/workspace

volumes:
  pawflow-data:
  workspace:
```

---

## 4. Security model

| Mode | Host access | Network | CPU/Memory | Isolation |
|------|------------|---------|------------|-----------|
| Local (native) | Full | Full | Unlimited | None |
| Docker (Claude Code) | MCP tools only | MCP + API | Configurable | Container |
| Docker (relay) | Mounted dir | Full | 2 CPU / 2GB | Container |
| Docker (ephemeral shells) | Mounted dir | None | 2 CPU / 1GB | Container + read-only |
| Sidecar (Claude Code) | Shared volume | Internal | Pod limits | Container |
| Sidecar (relay) | Shared volume | Internal | Pod limits | Container |

---

## 5. Exec shell selection

The `exec` tool supports a `shell` parameter:

| Shell | Description |
|-------|-------------|
| `bash` | System bash (Git Bash on Windows) |
| `powershell` | PowerShell |
| `cmd` | Windows CMD |
| `python` | Python interpreter |
| `node` | Node.js |
| `docker-python` | Python in ephemeral Docker container |
| `docker-node` | Node.js in ephemeral Docker container |
| `docker-bash` | Bash in ephemeral Docker container |

`docker-*` shells are only available in `docker` mode. In `sidecar` mode, exec commands run inside the relay sidecar.

On the host, `bash` (Windows), `python`, `node` and `powershell` (Windows) run
as an explicit argument vector (`bash.exe -c <command>`, `python -c`,
`node -e`), not through `shell=True`; see `docs/docker.md` §3 for why.

---

## 6. PawFlow SDK

The `pawflow` Python module is pre-installed in all PawFlow containers. It provides synchronous access to PawFlow tools via the tool relay WebSocket.

```python
from pawflow import fs, tools

# Filesystem operations
data = fs.read_file("config.json")
fs.write_file("output.txt", "processed")
files = fs.list_dir("src/")

# Any PawFlow tool
result = tools.call("generate_image", prompt="a logo", width=256)
```

Works in: ExecuteScript (containerized), custom Docker scripts, any container with `PAWFLOW_TOOL_RELAY_URL` set.

The agent `execute_script` tool also runs it on a relay, in the container or
with `local=true`, optionally in a persistent Python kernel that keeps
variables between calls. See [docker.md](docker.md#5-pawflow-sdk).

---

## 7. Environment variable reference

| Variable | Used by | Description |
|----------|---------|-------------|
| `PAWFLOW_EXEC_MODE` | PawFlow | Override execution mode: `local`, `docker`, `sidecar` |
| `PAWFLOW_HOST_WORKDIR` | PawFlow (DinD) | Host path mapped to container workdir (for child volume mounts) |
| `PAWFLOW_WORKDIR` | PawFlow (DinD) | Container workdir path (default: `/workspace`) |
| `PAWFLOW_CLAUDE_SIDECAR_URL` | PawFlow (sidecar) | WebSocket URL of Claude Code sidecar |
| `PAWFLOW_DOCKER_IMAGE` | Containers | Image name (set in Dockerfile, used for detection) |
| `PAWFLOW_TOOL_RELAY_URL` | MCP bridge / sidecars | Tool relay WebSocket URL |
| `PAWFLOW_TOOL_RELAY_TOKEN` | MCP bridge / sidecars | Auth token for tool relay |
| `PAWFLOW_RELAY_TOKEN` | Relay containers | Relay auth token, read at startup and removed from the relay's environment; never passed as `--token` by PawFlow's own launchers |
| `PAWFLOW_USER_ID` | MCP bridge | User context for tool execution |
| `PAWFLOW_CONVERSATION_ID` | MCP bridge | Conversation context |
| `PAWFLOW_AGENT_NAME` | MCP bridge | Agent identity |
| `PAWFLOW_FS_ROOT` | Relay containers | Mounted workspace root path |
