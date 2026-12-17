"""Persistent interactive Codex TUI sessions observed through the CCI MITM.

The transport primitives are shared with ``InteractiveClaudeCodePool`` (tmux,
container lifecycle, transparent TLS proxy). Codex-specific startup lives here.
OAuth credentials are deliberately *not* reserved per live session: OpenAI
credentials are safe to share across concurrent Codex agents, while refreshes
remain serialized by ``CodexSessionMixin``'s per-slot refresh lock.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess  # nosec B404
import threading
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import core.paths as _paths
from core._codex_composer_guard import CodexComposerGuardMixin
from core._cci_pool_spawn import (
    OBSERVATION_HOOK_TIMEOUT_SECONDS, InteractiveContainer,
    _InteractiveContainerSpawnMixin)
from core.cc_interactive_certs import generate_leaf
from core.claude_code_interactive_pool import InteractiveClaudeCodePool
from core.docker_utils import docker_cmd, get_host_ip


def _docker(cmd, **kwargs):
    """``subprocess.run(cmd)`` for a docker command, on the relay host when
    the container it names was started there (core/cli_runtime/registry)."""
    from core.cli_runtime.registry import docker_run
    prefix = docker_cmd()
    return docker_run(
        list(cmd[len(prefix):]),
        lambda args, **kw: subprocess.run(prefix + args, **kw),  # nosec B603
        **kwargs)
from core.managed_mcp_spec import (
    MANAGED_MCP_LAUNCH_REVISION,
    MANAGED_MCP_OBSERVATION_MODE,
    managed_mcp_spec,
)

logger = logging.getLogger(__name__)

#: The Codex TUI prints its remaining budget in the status bar:
#: ``gpt-5.6-sol medium  ~  context left 74%``. It is the only place the
#: session's real context window is observable at all -- the Responses API
#: reports prompt sizes but never the window they are measured against.
_CONTEXT_LEFT_RE = re.compile(r"context\s+left\s+(\d+(?:\.\d+)?)\s*%",
                              re.IGNORECASE)

# Below this occupancy the derivation is not worth trusting: the TUI rounds to
# a whole percent, so at 5% used a +-0.5 point error moves the derived window
# by +-10%. At 15% used the same error is worth under 4%.
_MIN_OCCUPANCY_FOR_WINDOW = 0.15
# Replacing the stored window on every turn would make the gauge denominator
# wobble with the TUI's rounding -- the exact defect class this value exists to
# remove. Only a genuine change (a different model, a [1m] variant) moves it.
_WINDOW_REPLACE_TOLERANCE = 0.05


def context_left_fraction(pane: str):
    """Fraction of the Codex context window still free, or None.

    The last match wins: the status bar is redrawn at the bottom of the pane,
    so an older value may still be visible higher up in the transcript.
    """
    matches = _CONTEXT_LEFT_RE.findall(pane or "")
    if not matches:
        return None
    try:
        value = float(matches[-1])
    except (TypeError, ValueError):
        return None
    if not 0.0 <= value <= 100.0:
        return None
    return value / 100.0


def derive_context_window(used_tokens: int, left_fraction, *,
                          previous: int = 0) -> int:
    """Turn (measured prompt size, TUI percentage) into a window in tokens.

    PawFlow measures ``used`` exactly -- it is the ``input_tokens`` the
    Responses API reported on the wire -- and Codex displays what fraction of
    the window is left. The window is the one unknown, so it follows:
    ``window = used / (1 - left)``.

    Returns ``previous`` unchanged when the reading is not trustworthy or when
    the new derivation agrees with it, so the denominator stays put instead of
    breathing with the TUI's rounding.
    """
    try:
        used = int(used_tokens or 0)
    except (TypeError, ValueError):
        used = 0
    prev = max(0, int(previous or 0))
    if used <= 0 or left_fraction is None:
        return prev
    occupancy = 1.0 - float(left_fraction)
    if occupancy < _MIN_OCCUPANCY_FOR_WINDOW:
        return prev
    derived = int(round((used / occupancy) / 1000.0)) * 1000
    if derived <= 0:
        return prev
    if prev and abs(derived - prev) <= prev * _WINDOW_REPLACE_TOLERANCE:
        return prev
    return derived


class _CodexInteractiveSpawnMixin(_InteractiveContainerSpawnMixin):
    @staticmethod
    def _session_root():
        return _paths.CODEX_SESSIONS_DIR

    @staticmethod
    def _container_kind() -> str:
        return "codex-interactive"

    @staticmethod
    def _container_name_tag() -> str:
        return "codexi"

    @staticmethod
    def _container_image() -> str:
        return os.environ.get(
            "PAWFLOW_CODEX_IMAGE", "pawflow-claude-code:latest")

    @staticmethod
    def _codex_base_url(client) -> str:
        base_url = getattr(client, "base_url", "")
        if callable(base_url):
            base_url = base_url()
        elif isinstance(base_url, property):
            base_url = ""
        return str(base_url or "").strip().rstrip("/")

    @classmethod
    def _codex_endpoint(cls, client) -> tuple[str, int, str, str, int]:
        base_url = cls._codex_base_url(client)
        if base_url:
            parsed = urlparse(
                base_url if "//" in base_url else "https://" + base_url)
            scheme = (parsed.scheme or "https").lower()
            if scheme not in ("http", "https"):
                raise ValueError(
                    "codex-interactive MITM requires an HTTP(S) base_url; "
                    f"got {base_url!r}")
            if not parsed.hostname:
                raise ValueError(
                    "codex-interactive MITM base_url requires a hostname; "
                    f"got {base_url!r}")
            host = parsed.hostname
            upstream_port = parsed.port or (443 if scheme == "https" else 80)
            netloc = host
            if parsed.port or scheme == "http":
                netloc = f"{host}:{upstream_port}"
            # Codex always talks TLS to the local MITM. The proxy then uses the
            # configured upstream scheme, so an http:// upstream is supported
            # without weakening the CLI-facing connection.
            codex_base_url = (
                f"https://{netloc}{(parsed.path or '').rstrip('/')}")
            return (host, upstream_port, scheme, codex_base_url.rstrip("/"),
                    upstream_port)

        api_key = getattr(client, "api_key", "")
        if callable(api_key):
            api_key = api_key()
        elif isinstance(api_key, property):
            api_key = ""
        # OAuth/subscription traffic uses ChatGPT's Codex backend. API-key
        # traffic uses the public API. Neither path mutates OPENAI_BASE_URL.
        host = "api.openai.com" if api_key else "chatgpt.com"
        return host, 443, "https", "", 443

    def _start_new(self, client, model: str, user_id: str, conversation_id: str,
                   agent_name: str, key: tuple[str, str, str, str],
                   pool_index: int = -1) -> InteractiveContainer:
        from services.cc_interactive_event_service import (
            get_or_create_cc_interactive_event_service,
        )

        workdir = client._codex_get_session_workdir(
            conversation_id, agent_name, user_id)
        # Relay execution (docs/RELAY_CLI_EXECUTION_PLAN.md): resolved first,
        # so a missing relay fails before any credential slot is touched.
        relay_rt = self._relay_runtime(client, user_id, conversation_id, agent_name)
        if relay_rt is not None:
            relay_rt.prepare()
        client._codex_setup_credentials(
            workdir, pool_index=pool_index, user_id=user_id,
            conversation_id=conversation_id)
        selected_pool_index = int(
            getattr(client, "_current_pool_index", -1) or 0)
        if getattr(client, "api_key", ""):
            selected_pool_index = -1
        _mcp_path, internal_token = client._codex_setup_mcp_config(
            workdir, user_id, conversation_id, agent_name,
            trusted_project=self._container_workdir(
                user_id, conversation_id, agent_name))
        if relay_rt is not None and _mcp_path and Path(_mcp_path).is_file():
            # The container reaches PawFlow through the relay's tunnel.
            Path(_mcp_path).write_text(relay_rt.runtime_url(
                Path(_mcp_path).read_text(encoding="utf-8")), encoding="utf-8")

        observation_mode = self._observation_mode_for(client)
        managed = observation_mode == MANAGED_MCP_OBSERVATION_MODE
        provider = self._client_provider(client) or "codex-interactive"
        spec = managed_mcp_spec(provider) if managed else None
        if managed:
            # Managed MCP mode: Codex keeps its own vendor endpoint (the
            # configured base_url when there is one), no local TLS endpoint,
            # no CA, no Responses MITM.
            upstream_host, upstream_port, upstream_scheme = "", 0, ""
            codex_base_url = self._codex_base_url(client)
            listen_port = 0
        else:
            (upstream_host, upstream_port, upstream_scheme, codex_base_url,
             listen_port) = self._codex_endpoint(client)
        # Egress through the user's relay (docs/LLM_EGRESS_RELAY.md); the
        # vendor host is the in-container MITM in MITM mode.
        egress_sig, egress_env, egress_proxy = self._egress_launch(
            client, user_id, conversation_id,
            mitm_hosts=(() if managed else (upstream_host,)))
        if relay_rt is not None:
            egress_env = {key: relay_rt.runtime_url(str(value))
                          for key, value in egress_env.items()}
            egress_proxy = relay_rt.runtime_url(egress_proxy)
            codex_base_url = relay_rt.runtime_url(codex_base_url)
        from core.cli_process_config import shell_cli_environment
        cli_environment = shell_cli_environment(
            client, managed=egress_env, user_id=user_id,
            conversation_id=conversation_id)
        cert_dir = Path(workdir) / ".pawflow_cci" / "certs"
        if not managed:
            generate_leaf(cert_dir, common_name=upstream_host)

        event_url, event_token, event_service = (
            get_or_create_cc_interactive_event_service())
        host_ip = get_host_ip()
        event_url = event_url.replace(
            "localhost", host_ip).replace("127.0.0.1", host_ip)
        if relay_rt is not None:
            event_url = relay_rt.runtime_url(event_url)
        session_token = uuid.uuid4().hex
        event_service.register_session(
            session_token, user_id=user_id, conversation_id=conversation_id,
            agent_name=agent_name, provider=provider,
            llm_service=getattr(client, "_agent_service", "") or "",
            observation_mode=observation_mode)

        name = self._spawn_container(
            user_id=user_id, conversation_id=conversation_id,
            agent_name=agent_name, upstream_host=upstream_host,
            intercept=not managed, relay_runtime=relay_rt)
        physical_workdir = self._physical_container_workdir(
            user_id, conversation_id, agent_name)
        container_workdir = self._container_workdir(
            user_id, conversation_id, agent_name)
        state = InteractiveContainer(
            key=key, name=name, workdir=workdir,
            container_workdir=container_workdir,
            session_token=session_token,
            event_service_id=getattr(event_service, "service_id", ""),
            internal_token=internal_token,
            service_id=getattr(client, "_agent_service", "") or "",
            svc_pool_idx=selected_pool_index, user_id=user_id,
            conv_id=conversation_id, provider=provider,
            observation_mode=observation_mode,
            launch_revision=MANAGED_MCP_LAUNCH_REVISION if managed else "",
            egress=egress_sig,
            execution_relay=self._execution_relay_ref(client),
            runtime_id=relay_rt.runtime_id if relay_rt is not None else "")
        try:
            self._write_codex_hooks(workdir)
            if not managed:
                self._install_ca(name, physical_workdir)
                self._start_proxy(
                    name=name, container_workdir=physical_workdir,
                    session_token=session_token, event_url=event_url,
                    event_token=event_token, internal_token=internal_token,
                    upstream_host=upstream_host, upstream_port=upstream_port,
                    upstream_scheme=upstream_scheme, listen_port=listen_port,
                    egress_proxy=egress_proxy)
                state.proxy_started = True
            self._start_codex_tmux(
                name=name, container_workdir=physical_workdir, model=model,
                effort=client._cfg("effort", "")
                if hasattr(client, "_cfg") else "",
                session_token=session_token, event_url=event_url,
                event_token=event_token, internal_token=internal_token,
                codex_base_url=codex_base_url,
                cli_environment=cli_environment,
                hook_client=spec.hook_client if spec else "codex")

            state.claude_started = True
        except Exception:
            _docker(
                docker_cmd() + ["rm", "-f", name],
                capture_output=True, timeout=15)  # nosec B603
            raise
        return state

    @staticmethod
    def _write_codex_hooks(workdir: str) -> None:
        handler = {
            "type": "command",
            "command": "python3 /opt/pawflow/cc_interactive_hook.py",
            "timeout": OBSERVATION_HOOK_TIMEOUT_SECONDS,
        }
        hooks = {name: [{"hooks": [handler]}] for name in (
            "SessionStart", "UserPromptSubmit", "Stop", "PreCompact",
            "PostCompact", "SessionEnd")}
        hooks["PreToolUse"] = [{
            "matcher": r"^(functions\.)?request_user_input(_async)?$",
            "hooks": [{
                "type": "command",
                "command": "python3 /opt/pawflow/cc_interactive_hook.py --event PreToolUse",
                "timeout": 3600,
            }],
        }]
        path = Path(workdir) / ".codex" / "hooks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "description": "PawFlow Codex interactive lifecycle bridge",
            "hooks": hooks,
        }, indent=2) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)

    def _start_codex_tmux(self, *, name: str, container_workdir: str,
                          model: str, effort: str, session_token: str,
                          event_url: str, event_token: str,
                          internal_token: str, codex_base_url: str = "",
                          cli_environment: str = "",
                          hook_client: str = "") -> None:
        parts = container_workdir.lstrip("/").split("/")
        if len(parts) < 3 or parts[0] != "cc_sessions_host":
            raise ValueError(
                "container_workdir must be under /cc_sessions_host/<user>; "
                f"got {container_workdir!r}")
        user_slot = "/cc_sessions_host/" + parts[1]
        ns_workdir = "/cc_sessions/" + "/".join(parts[2:])
        args = [
            "codex",
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust",
            "--no-alt-screen",
        ]
        if model:
            args.extend(["--model", model])
        if effort:
            normalized = {"max": "xhigh", "maximum": "xhigh",
                          "extra": "xhigh"}.get(
                              effort.strip().lower(), effort.strip().lower())
            args.extend(["-c", f'model_reasoning_effort="{normalized}"'])
            args.extend(["-c", 'model_reasoning_summary="auto"'])
        # No `--disable`, exactly like `codex app-server` (see
        # `_codex_app_stream`, which launches codex with no tool blocklist at
        # all). The blocklist `codex exec` carries forces the agent through
        # the MCP bridge, but this provider hands codex a bootstrap it can
        # only reach locally -- `.pawflow_cci/initial_context.md` lives in the
        # session workdir, and the MCP `read` resolves against the relay,
        # which does not serve this root. Blocking every builtin left codex
        # with no way to read its own cold-start context, and no way to open
        # the attachments `_cci_materialize_images` writes next to it.
        # Steering toward PawFlow tools for user work stays a prompt
        # concern, as it already is for app-server.
        quoted = " ".join(shlex.quote(arg) for arg in args)
        drop_privs = (f"setpriv --reuid={self.run_uid} --regid={self.run_gid} "
                      "--clear-groups --")
        chown_step = f"chown -R {self.run_uid}:{self.run_gid} .codex"
        from core.cli_runtime.registry import backend_for
        if backend_for(name) is not None:
            # Relay-hosted session view (FUSE): ownership does not apply.
            chown_step = f"({chown_step} 2>/dev/null || true)"
        endpoint_env = (
            f"OPENAI_BASE_URL={shlex.quote(codex_base_url)} "
            if codex_base_url else "")
        hook_client_env = (
            f"PAWFLOW_CCI_HOOK_CLIENT={shlex.quote(hook_client)} "
            if hook_client else "")
        shell = (
            "mkdir -p /cc_sessions && "
            f"mount --bind {shlex.quote(user_slot)} /cc_sessions && "
            f"cd {shlex.quote(ns_workdir)} && "
            f"mkdir -p .codex && {chown_step} && ("
            f"{drop_privs} tmux kill-session -t pawflow 2>/dev/null || true; "
            f"{drop_privs} tmux new-session -d -s pawflow -x 220 -y 50 "
            f"'env {cli_environment + ' ' if cli_environment else ''}"
            f"HOME={shlex.quote(ns_workdir)} USER=pawflow "
            f"CODEX_HOME={shlex.quote(ns_workdir + '/.codex')} "
            f"PAWFLOW_CCI_SESSION_TOKEN={shlex.quote(session_token)} "
            f"PAWFLOW_CCI_EVENT_URL={shlex.quote(event_url)} "
            f"PAWFLOW_CCI_EVENT_TOKEN={shlex.quote(event_token)} "
            f"PAWFLOW_INTERNAL_TOKEN={shlex.quote(internal_token)} "
            f"PAWFLOW_CCI_INJECTED_PROMPTS={shlex.quote(ns_workdir + '/.pawflow_cci/injected_prompts.jsonl')} "
            f"{hook_client_env}"
            f"{endpoint_env}TERM=xterm-256color {quoted}'; "
            f"{drop_privs} tmux set-window-option -t pawflow window-size manual 2>/dev/null || true; "
            f"{drop_privs} tmux set-window-option -t pawflow aggressive-resize off 2>/dev/null || true)")
        result = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", "root", name,
                            "setsid", "--wait", "unshare", "-m",
                            "--propagation", "unchanged", "--",
                            "bash", "-lc", shell],
            capture_output=True, text=True, timeout=15)
        if result.returncode != 0:
            raise RuntimeError(
                f"Failed to start Codex tmux: {result.stderr[:500]}")
        probe = _docker(  # nosec B603
            docker_cmd() + ["exec", "--user", self._user_spec(), name,
                            "tmux", "has-session", "-t", "pawflow"],
            capture_output=True, text=True, timeout=10)
        if probe.returncode != 0:
            raise RuntimeError(
                "Codex tmux session exited during startup: "
                f"{(probe.stderr or probe.stdout or '').strip()[:500]}")


class CodexInteractivePool(_CodexInteractiveSpawnMixin,
                           CodexComposerGuardMixin,
                           InteractiveClaudeCodePool):
    _instance: Optional["CodexInteractivePool"] = None
    _instance_lock = threading.Lock()
    # NOT a gate. Readiness combines two structural facts Codex/tmux expose:
    # this launch owns a UUID thread-writer lock, and the live pane exposes the
    # application cursor that Codex only renders for an editable composer. It
    # deliberately reads no model, version, placeholder, footer or pane text.
    # The transport proof remains `_paste_landed` below; a missed readiness
    # observation adds bounded latency but never decides that a turn cannot
    # happen.
    _REQUIRE_PROMPT_READY = False
    # The advisory wait stays short. Claude Code keeps its own timeout and
    # text-based detector; nothing here changes that pool.
    _PROMPT_READY_SECONDS = 12.0
    # Codex can drop the first Enter after a pasted prompt. The transport sends
    # two Enters 200ms apart. Verification may retry Enter only when the real
    # composer is structurally recognised and still holds the pasted chip.
    _INITIAL_SUBMIT_ENTERS = 2
    _SUBMIT_DELAY_DEFAULT = 0.2
    # A Codex live preempt is not accepted until UserPromptSubmit or the MITM
    # proves that this exact paste left the composer.  The generic pool's
    # background verifier is too late: its caller has already suppressed the
    # PendingQueue rescue by then.
    _VERIFY_INTERRUPT_SYNCHRONOUS = True
    _PREPARE_INTERRUPT_BEFORE_PASTE = True

    # The Codex TUI never renders pasted text: it replaces it with an
    # attachment chip. The prompt sitting unsent in the input box therefore
    # looks, to a text probe, exactly like a prompt that was accepted --
    # which is how six pastes stacked up in one composer while every send
    # reported success. The chip is the signal instead.
    _PASTE_CHIP_MARKERS = ("[pasted content", "[image ")
    # codex-cli 0.156 draws `›`; earlier releases drew `>`.
    _COMPOSER_PROMPT_PREFIX = ("›", ">")
    _PASTE_SETTLE_DEFAULT = 0.2
    # One paste: the chip above is how this verifier proves a paste landed,
    # and pieces would stack one chip per piece.
    _PASTE_CHUNK_MAX_CHARS = 0
    # Not measured on the Codex TUI: leave its prompts untouched.
    _COMPOSER_MODE_PREFIXES = ()
    # Space Space Esc Esc on Codex can reach the backtrack overlay; its own
    # verifier already refuses a stranded chip without clearing it.
    _CLEAR_STRANDED_ON_FAILED_SEND = False

    def _paste_settle_seconds(self) -> float:
        return min(0.2, super()._paste_settle_seconds())

    def _submit_delay_seconds(self) -> float:
        return min(0.2, super()._submit_delay_seconds())

    def _wait_for_prompt_ready(self, name: str, *,
                               timeout: Optional[float] = None) -> bool:
        """Wait for Codex to expose a stable, editable composer.

        TUI labels, model names, versions and prompt suggestions are display
        text, not readiness contracts.  Codex supplies a writer lock for the
        thread created by this launch, and its TUI only exposes an application
        cursor while the composer accepts input. Tmux additionally proves the
        pane is alive, accepts input and is outside copy mode. Two identical
        observations reject transient launch state. Failure remains advisory (see
        ``_REQUIRE_PROMPT_READY``); the paste observation is authoritative.
        """
        if timeout is None:
            configured = os.environ.get(
                "PAWFLOW_CCI_PROMPT_READY_TIMEOUT_SECONDS", "")
            try:
                timeout = (float(configured) if configured
                           else self._PROMPT_READY_SECONDS)
            except ValueError:
                timeout = self._PROMPT_READY_SECONDS
        timeout = max(0.0, float(timeout))
        deadline = time.time() + timeout
        previous = None
        with self._lock:
            state = next((item for item in self._sessions.values() if item.name == name), None)
        while True:
            if state is not None:
                self._check_native_compaction(state)
            current = self._codex_readiness_state(name)
            if state is not None:
                self._check_native_compaction(state)
            if timeout <= 0:
                return current is not None
            if current is not None and current == previous:
                return True
            previous = current
            if time.time() >= deadline:
                return False
            time.sleep(0.2)

    def _codex_readiness_state(self, name: str):
        """Return the current Codex thread and editable terminal cursor."""
        thread_id = self._current_codex_thread(name)
        cursor = self._tmux_composer_cursor(name)
        if thread_id is None or cursor is None:
            return None
        return thread_id, *cursor

    def _current_codex_thread(self, name: str) -> Optional[str]:
        """Return the UUID lock created for this container's Codex thread."""
        with self._lock:
            state = next(
                (item for item in self._sessions.values()
                 if item.name == name), None)
        if state is None:
            return None
        lock_dir = Path(state.workdir) / ".codex" / "thread-writer-locks"
        candidates = []
        try:
            for path in lock_dir.glob("*.lock"):
                try:
                    thread_id = str(uuid.UUID(path.stem))
                    modified = path.stat().st_mtime
                except (OSError, ValueError):
                    continue
                if modified >= state.created_at:
                    candidates.append((modified, thread_id))
        except OSError:
            return None
        if not candidates:
            return None
        return max(candidates)[1]

    def _tmux_composer_cursor(self, name: str):
        """Return the cursor only while tmux can deliver input to the TUI."""
        # display-message sanitizes literal tabs to underscores, so a tab
        # format followed by split("\t") can never yield these six fields.
        # Every value is numeric; a printable pipe is therefore unambiguous.
        fmt = ("#{cursor_flag}|#{pane_in_mode}|#{pane_dead}"
               "|#{pane_input_off}|#{cursor_x}|#{cursor_y}")
        try:
            result = _docker(  # nosec B603
                docker_cmd() + [
                    "exec", "--user", self._user_spec(), name,
                    "tmux", "display-message", "-p", "-t", "pawflow", fmt,
                ],
                capture_output=True, text=True, timeout=10)
        except Exception:
            return None
        if result.returncode != 0:
            return None
        fields = (result.stdout or "").strip().split("|")
        if len(fields) != 6:
            return None
        (cursor_flag, pane_in_mode, pane_dead, pane_input_off,
         cursor_x, cursor_y) = fields
        if (cursor_flag, pane_in_mode, pane_dead, pane_input_off) != (
                "1", "0", "0", "0"):
            return None
        try:
            return int(cursor_x), int(cursor_y)
        except ValueError:
            return None

    def _pane_diagnostic(self, name: str) -> str:
        """Never copy the Codex pane (and potentially prompts) into logs."""
        return ""

    def _prepare_prompt_input(self, state: InteractiveContainer) -> bool:
        """Put Codex in its canonical input state before the paste.

        ONE Esc stops a running turn or dismisses an active TUI mode. An idle
        composer gets none: there Esc only primes backtrack ("esc again to
        edit previous message"), and any second Esc opens the overlay, which
        drops the paste and turns Enter into a rewind that re-submits the
        previous prompt (codex-cli 0.167, GameDev3 2026-11-07 08:15Z; see
        core/_codex_composer_guard.py). If the overlay is open anyway, close it.
        """
        self._check_native_compaction(state)
        if self._composer_is_idle(self._pane_text(state.name)):
            return True
        if not self.send_keys(state, ["Escape"]):
            return False
        return self._leave_input_overlay(state)

    def _with_expected_paste(self, state: InteractiveContainer, text: str,
                             send) -> bool:
        """Run one send with its paste recorded for the Enter guard."""
        with state.send_lock:
            state.expected_paste = self._composer_safe_text(text)
            try:
                return send()
            finally:
                state.expected_paste = ""

    def send_text(self, state: InteractiveContainer, text: str) -> bool:
        self._check_native_compaction(state)
        try:
            sent = self._with_expected_paste(
                state, text, lambda: super(CodexInteractivePool, self)
                .send_text(state, text))
        except Exception:
            self._check_native_compaction(state)
            raise
        self._check_native_compaction(state)
        return sent

    def send_interrupt(self, state: InteractiveContainer, text: str) -> bool:
        self._check_native_compaction(state)
        try:
            sent = self._with_expected_paste(
                state, text, lambda: super(CodexInteractivePool, self)
                .send_interrupt(state, text))
        except Exception:
            self._check_native_compaction(state)
            raise
        self._check_native_compaction(state)
        return sent

    def send_queued(self, state: InteractiveContainer, text: str) -> bool:
        self._check_native_compaction(state)
        with state.send_lock:
            if not self._leave_input_overlay(state):
                return False
            state.queued_paste_pending = True
            try:
                sent = self._with_expected_paste(
                    state, text, lambda: super(CodexInteractivePool, self)
                    .send_queued(state, text))
            except Exception:
                self._check_native_compaction(state)
                raise
            finally:
                state.queued_paste_pending = False
        self._check_native_compaction(state)
        return sent

    def _check_native_compaction(self, state: InteractiveContainer) -> None:
        """Preserve compaction handoff across readiness and transport failures."""
        try:
            from services.cc_interactive_event_service import (
                get_or_create_cc_interactive_event_service)
            service = get_or_create_cc_interactive_event_service()[2]
            events = service.session_state(state.session_token)
        except Exception:
            # Isolated transport diagnostics may have no event service.
            events = None
        if events is not None:
            self._raise_native_compaction(
                state, getattr(events, "native_compact_hook", ""))

    @staticmethod
    def _raise_native_compaction(state: InteractiveContainer, hook: str) -> None:
        if hook not in {"PreCompact", "PostCompact"}:
            return
        from core.llm_client import CCCompactDetected
        state.last_error = ""
        logger.warning(
            "[codex-interactive] %s detected during prompt submission "
            "for %s — handing context to PawFlow", hook, state.name)
        raise CCCompactDetected(
            f"Codex interactive {hook} hook detected during submission")

    def _paste_landed(self, state: InteractiveContainer, text: str,
                      before_pane: str = "") -> bool:
        # Strict: only the composer's content proves the paste. "The pane
        # changed" is also what the backtrack overlay opening looks like, and
        # accepting it pressed Enter -- a rewind -- into that overlay.
        landed = self._strict_paste_landed(state, text, before_pane)
        if landed:
            # A pane reaction proves the transport directly. Keep later turns
            # off the cold-start wait even when its structural probe missed.
            state.prompt_ready = True
        return landed

    def _verify_submitted(self, state: InteractiveContainer, text: str, *,
                          event_service=None,
                          submit_marker=(0, 0),
                          journal_since=None):
        """Prove submission, retrying only a visibly stranded pasted chip.

        Codex collapses pasted text into a chip, so the inherited
        fragment-absence rule is never valid here. Production submission is
        confirmed only by the exact UserPromptSubmit digest or the corresponding
        MITM request -- or by Codex's own journal: its history.jsonl holds a
        message from the Enter that accepted it. Behind a running tool the
        hook comes only when the model reads the message (measured
        2026-09-26: two minutes later), so without the journal a correctly
        queued message was declared unsubmitted. Pane state can authorize an
        Enter retry only when the structurally recognised composer still
        holds the pasted chip. Unknown chrome, a stale transcript and a
        running turn never authorize input.
        """
        configured = os.environ.get("PAWFLOW_CCI_SUBMIT_VERIFY_SECONDS", "")
        try:
            window = (float(configured) if configured
                      else max(6.0, min(
                          30.0, 2.0 + len((text or "").encode("utf-8")) / 4096.0)))
        except ValueError:
            window = 6.0
        if window <= 0:
            return True
        max_enter_retries = 3
        proof_window = window / (max_enter_retries + 1)
        configured_grace = os.environ.get(
            "PAWFLOW_CCI_SUBMIT_GRACE_SECONDS", "")
        try:
            submit_grace = (float(configured_grace) if configured_grace
                            else 45.0)
        except ValueError:
            submit_grace = 45.0
        if event_service is not None:
            after_submit, after_request = submit_marker
            saw_other_submit = False
            graced = False
            enter_retries = 0
            proof_attempts_remaining = max_enter_retries + 1
            while proof_attempts_remaining:
                proof = event_service.wait_for_prompt_submission(
                    state.session_token, text,
                    after_submit=after_submit,
                    after_request=after_request,
                    timeout=proof_window)
                proof_attempts_remaining -= 1
                self._raise_native_compaction(state, proof)
                if proof in {"hook", "request"}:
                    logger.debug(
                        "[codex-interactive] prompt submission confirmed for "
                        "%s by %s", state.name, proof)
                    return True
                if self._journal_status(state, text, journal_since):
                    logger.debug(
                        "[codex-interactive] prompt submission confirmed for "
                        "%s by its journal", state.name)
                    return True
                if proof == "fragment":
                    state.last_error = (
                        "Codex submitted only a fragment of the pasted prompt")
                    logger.error(
                        "[codex-interactive] fragmented prompt submission for "
                        "%s; refusing the incomplete turn", state.name)
                    return False
                if proof == "other":
                    # Enter did submit something, but not the prompt whose
                    # receipt we are waiting for (typically a stale preempt
                    # stranded in the composer).  Advance past that receipt and
                    # give the expected prompt one full acknowledgement window;
                    # do not claim that no UserPromptSubmit happened.
                    if saw_other_submit:
                        state.last_error = (
                            "A different Codex prompt was submitted while the "
                            "expected prompt remained unacknowledged")
                        return False
                    saw_other_submit = True
                    try:
                        after_submit, after_request = (
                            event_service.submission_marker(state.session_token))
                    except Exception:
                        logger.debug(
                            "[codex-interactive] could not refresh the prompt "
                            "submission marker for %s", state.name,
                            exc_info=True)
                    proof_attempts_remaining = max_enter_retries + 1
                    logger.warning(
                        "[codex-interactive] a different prompt was submitted "
                        "for %s; still waiting for the expected prompt",
                        state.name)
                    continue
                pane = self._pane_text(state.name)
                holds = self._pane_holds_unsent_paste(pane) if pane else None
                if holds is True and enter_retries < max_enter_retries:
                    enter_retries += 1
                    logger.warning(
                        "[codex-interactive] prompt remains in the composer "
                        "for %s; pressing evidence-gated Enter (retry %d/%d)",
                        state.name, enter_retries, max_enter_retries)
                    if not self.send_keys(state, ["Enter"]):
                        if not state.last_error:
                            state.last_error = (
                                "failed to retry stranded Codex prompt")
                        return False
                    continue
                if proof_attempts_remaining:
                    # A cold Codex session may clear the composer before its
                    # hook or first provider request reaches PawFlow. Consume
                    # the full configured proof window without adding another
                    # Enter unless the composer still visibly holds the chip.
                    continue
                if not graced and holds is not True and submit_grace > 0:
                    # Codex can accept a paste long after Enter (observed
                    # 2026-09-22: UserPromptSubmit 19 s after this window
                    # closed). Declaring failure then orphans the turn Codex
                    # runs anyway. Nothing is stranded in the composer, so
                    # wait once more for a receipt without pressing a key.
                    graced = True
                    proof_attempts_remaining = 1
                    proof_window = submit_grace
                    logger.warning(
                        "[codex-interactive] no submission receipt yet for "
                        "%s; waiting up to %.0fs more before failing",
                        state.name, submit_grace)
                    continue
                if holds is True:
                    reason = "the prompt remains in the composer"
                elif holds is False or (
                        pane and self._pane_shows_running(pane)):
                    reason = (
                        "the pane looks submitted but no hook/MITM receipt "
                        "arrived")
                else:
                    reason = "the submission pane is inconclusive"
                state.last_error = (
                    "Codex prompt submission was not confirmed after the "
                    f"canonical Enter sequence ({reason})")
                logger.error(
                    "[codex-interactive] prompt submission not confirmed for "
                    "%s after the canonical Enter sequence (%s; %s)",
                    state.name, reason,
                    self._pane_state_summary(self._pane_text(state.name)))
                return False

        # No event service is available only in isolated diagnostics/tests.
        interval = 0.3
        polls = max(1, int(proof_window / interval))
        reason = "the submission pane is inconclusive"
        enter_retries = 0
        while True:
            last_holds = None
            for _ in range(polls):
                if self._journal_status(state, text, journal_since):
                    return True
                pane = self._pane_text(state.name)
                holds = self._pane_holds_unsent_paste(pane) if pane else None
                last_holds = holds
                if holds is False or (pane and self._pane_shows_running(pane)):
                    return True
                if holds is True:
                    reason = "the prompt remains in the composer"
                time.sleep(interval)
            if last_holds is not True or enter_retries >= max_enter_retries:
                break
            enter_retries += 1
            if not self.send_keys(state, ["Enter"]):
                return False
        state.last_error = (
            "Codex prompt submission was not confirmed after the canonical "
            f"Enter sequence ({reason})")
        return False

    def __init__(self):
        super().__init__()
        # Same rule as the Claude Code interactive pool: idle eviction is
        # opt-in, never a silent default (see that pool for the incident).
        self._idle_ttl = float(os.environ.get(
            "PAWFLOW_CODEX_INTERACTIVE_IDLE_TTL_SECONDS", "0") or 0)

    def ensure_started(self, client, model: str, user_id: str,
                       conversation_id: str, agent_name: str,
                       before_launch=None) -> InteractiveContainer:
        """Reuse or launch a TUI session without reserving its OAuth slot."""
        idle_ttl = getattr(client, "idle_ttl_seconds", None)
        self.ensure_sweeper(
            idle_ttl_seconds=int(idle_ttl) if idle_ttl is not None else None)
        service_id = getattr(client, "_agent_service", "") or ""
        key = (user_id, conversation_id, agent_name, service_id)
        retired = None
        with self._lock:
            existing = self._sessions.get(key)
            container_alive = bool(existing and self._is_alive(existing.name))
            compatible = existing is None or self._session_compatible(
                existing, client)
            if (existing and container_alive and compatible
                    and self._tmux_is_alive(existing.name)):
                existing.last_used = time.time()
                return existing
            if existing:
                self._sessions.pop(key, None)
                if container_alive:
                    if not compatible:
                        logger.info(
                            "[codex-interactive] live session %s was launched "
                            "for %s/%s and cannot serve %s; recreating it",
                            existing.name, existing.provider,
                            existing.observation_mode,
                            self._client_provider(client) or "?")
                    else:
                        logger.warning(
                            "[codex-interactive] tmux session died inside live "
                            "container %s; recreating the interactive session",
                            existing.name)
                    self._recover_container_tokens(existing)
                    self._kill_container(existing.name)
                retired = existing
            if before_launch is not None:
                before_launch()
        if retired is not None:
            # Dead or killed, its event session must not outlive it: left
            # registered, its traffic is adopted as orphan captures. Outside
            # the pool lock -- the event service takes its own lock first.
            self._unregister_event_session(retired)
        state = self._start_new(
            client, model, user_id, conversation_id, agent_name, key,
            pool_index=-1)
        with self._lock:
            self._sessions[key] = state
        return state

    def _recover_container_tokens(self, state: InteractiveContainer) -> None:
        if (not state or state.svc_pool_idx < 0 or not state.service_id
                or not state.workdir):
            return
        try:
            from core.llm_providers._codex_credentials import (
                recover_tokens_from_workdir,
            )
            recover_tokens_from_workdir(
                state.workdir, state.service_id, state.svc_pool_idx,
                user_id=state.user_id, conv_id=state.conv_id)
        except Exception:
            logger.debug(
                "[codex-interactive] token recovery failed", exc_info=True)

    # OpenAI does not invalidate a refresh_token when it rotates, so containers
    # sharing a codex login never hold a dead one, and the Claude
    # `.credentials.json` sync of the base pool does not apply here.
    def _push_slot_tokens(self, state: InteractiveContainer) -> None:
        return

    def _sync_slot_credentials(self, state: InteractiveContainer) -> None:
        return

    def list_sessions(self, *args, **kwargs) -> list[dict]:
        rows = super().list_sessions(*args, **kwargs)
        for row in rows:
            # A managed session reports its concrete provider (codex_mcp);
            # everything else this pool owns is codex-interactive.
            if row.get("provider") in ("", "claude-code-interactive"):
                row["provider"] = "codex-interactive"
        return rows

    def list_sessions_snapshot(self, *args, **kwargs) -> list[dict]:
        rows = super().list_sessions_snapshot(*args, **kwargs)
        for row in rows:
            # A managed session reports its concrete provider (codex_mcp);
            # everything else this pool owns is codex-interactive.
            if row.get("provider") in ("", "claude-code-interactive"):
                row["provider"] = "codex-interactive"
        return rows
