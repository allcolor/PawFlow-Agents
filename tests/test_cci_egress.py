"""Claude Code interactive behind an LLM egress relay (docs/LLM_EGRESS_RELAY.md)."""

import base64
import socket
import threading
from types import SimpleNamespace

import pytest

from core import llm_egress
from core.llm_egress import EgressSettings


def _client(cfg, provider="claude-code-interactive", tmp_path=None):
    return SimpleNamespace(
        provider=provider, base_url="", api_key="", _agent_service="svc",
        _user_id="u", _conversation_id="c",
        _get_session_workdir=lambda c, a, u: str(tmp_path),
        _setup_credentials=lambda *a, **k: None,
        _setup_mcp_config=lambda *a, **k: (str(tmp_path / ".mcp.json"), "itok"),
        _cfg=lambda k, d="": cfg.get(k, d))


# ── signature / reuse ────────────────────────────────────────────────

def test_signature():
    assert llm_egress.signature(None) == ""
    assert llm_egress.signature(EgressSettings("R", True, False)) == "R|host=1|fallback=0"


def test_non_string_config_never_enables_egress():
    assert llm_egress.settings_from_config(lambda k, d=None: object()) is None


def test_session_recreated_when_egress_changes():
    from core.claude_code_interactive_pool import (
        InteractiveClaudeCodePool, InteractiveContainer)
    pool = InteractiveClaudeCodePool()
    state = InteractiveContainer(
        key=("u", "c", "a", "svc"), name="n", workdir="/w",
        container_workdir="/cc_sessions/c/a", session_token="s",
        event_service_id="e", internal_token="i")
    direct = SimpleNamespace(provider="claude-code-interactive",
                             _cfg=lambda k, d="": d)
    egress = SimpleNamespace(provider="claude-code-interactive",
                             _cfg=lambda k, d="": {"egress_relay": "R"}.get(k, d))
    assert pool._session_compatible(state, direct)
    assert not pool._session_compatible(state, egress)
    state.egress = "R|host=1|fallback=0"
    assert pool._session_compatible(state, egress)
    assert not pool._session_compatible(state, direct)


# ── launch wiring ────────────────────────────────────────────────────

def test_start_proxy_with_egress_skips_dns_and_passes_proxy(monkeypatch):
    from core.claude_code_interactive_pool import InteractiveClaudeCodePool
    calls = []

    class _Run:
        returncode = 0
        stdout = ""
        stderr = ""
    pool = InteractiveClaudeCodePool()
    monkeypatch.setattr(pool, "_resolve_upstream_ips",
                        lambda *a, **k: pytest.fail("no DNS on the server with egress"))
    monkeypatch.setattr("core.claude_code_interactive_pool.docker_cmd", lambda: ["docker"])
    monkeypatch.setattr("core.claude_code_interactive_pool.subprocess.run",
                        lambda cmd, **k: calls.append(cmd) or _Run())
    pool._start_proxy(
        name="ctr", container_workdir="/cc_sessions/u/c/a",
        session_token="s", event_url="wss://e", event_token="e",
        internal_token="i", egress_proxy="http://pawflow:tok@host.docker.internal:9090")
    cmd = calls[0]
    assert "PAWFLOW_EGRESS_PROXY=http://pawflow:tok@host.docker.internal:9090" in cmd
    assert "PAWFLOW_ANTHROPIC_UPSTREAM_IPS=" in cmd


def _launch(monkeypatch, tmp_path, cfg, provider="claude-code-interactive"):
    import core._cci_pool_spawn as spawn
    from core.claude_code_interactive_pool import InteractiveClaudeCodePool
    pool = InteractiveClaudeCodePool()
    seen = {}

    class _Events:
        service_id = "events"

        def register_session(self, token, **kw):
            pass
    monkeypatch.setattr(
        "services.cc_interactive_event_service.get_or_create_cc_interactive_event_service",
        lambda: ("wss://localhost:1/ws", "tok", _Events()))
    monkeypatch.setattr(spawn, "get_host_ip", lambda: "10.0.0.1")
    monkeypatch.setattr("core.docker_utils.get_host_ip", lambda: "host.docker.internal")
    monkeypatch.setattr(llm_egress, "_listener_port", lambda: 9090)
    monkeypatch.setattr(spawn, "generate_leaf", lambda *a, **k: None)
    monkeypatch.setattr(pool, "_spawn_container", lambda **kw: "ctr")
    monkeypatch.setattr(pool, "_write_hook_settings", lambda *a, **k: None)
    monkeypatch.setattr(pool, "_install_ca", lambda *a, **k: None)
    monkeypatch.setattr(pool, "_start_proxy", lambda **k: seen.update(proxy=k))
    monkeypatch.setattr(pool, "_start_claude_tmux", lambda **k: seen.update(tmux=k))
    state = pool._start_new(_client(cfg, provider, tmp_path), "opus", "u", "c", "a",
                            ("u", "c", "a", "svc"))
    return state, seen


def _env(cli_environment):
    import shlex
    return dict(part.split("=", 1) for part in shlex.split(cli_environment))


def test_mitm_launch_routes_cli_and_upstream_through_egress(monkeypatch, tmp_path):
    state, seen = _launch(monkeypatch, tmp_path, {"egress_relay": "Laptop"})
    assert state.egress == "Laptop|host=1|fallback=0"
    env = _env(seen["tmux"]["cli_environment"])
    assert env["HTTPS_PROXY"].startswith("http://pawflow:v1.")
    assert env["HTTPS_PROXY"].endswith("@host.docker.internal:9090")
    assert env["HTTP_PROXY"] == env["HTTPS_PROXY"]
    # The vendor host is the in-container MITM: that hop stays direct.
    assert "api.anthropic.com" in env["NO_PROXY"].split(",")
    proxy = seen["proxy"]["egress_proxy"]
    token = proxy.split(":", 2)[2].split("@")[0]
    claims = llm_egress.verify_token(token)
    assert (claims.user_id, claims.conv_id, claims.relay_id) == ("u", "c", "Laptop")


def test_launch_without_egress_is_unchanged(monkeypatch, tmp_path):
    state, seen = _launch(monkeypatch, tmp_path, {})
    assert state.egress == ""
    assert seen["proxy"]["egress_proxy"] == ""
    assert "HTTPS_PROXY" not in seen["tmux"]["cli_environment"]


def test_managed_launch_proxies_vendor_host_too(monkeypatch, tmp_path):
    state, seen = _launch(monkeypatch, tmp_path, {"egress_relay": "Laptop"},
                          provider="cc_mcp")
    assert "proxy" not in seen  # no MITM in managed mode
    env = _env(seen["tmux"]["cli_environment"])
    assert "api.anthropic.com" not in env["NO_PROXY"].split(",")
    assert env["HTTPS_PROXY"].startswith("http://pawflow:")


def test_unresolvable_egress_relay_fails_launch(monkeypatch, tmp_path):
    from core.relay_proxy_url import CONV_RELAY_EXPR
    monkeypatch.setattr("core.expression.resolve_expression", lambda *a, **k: "")
    with pytest.raises(ValueError, match="egress_relay"):
        _launch(monkeypatch, tmp_path, {"egress_relay": CONV_RELAY_EXPR})


# ── MITM upstream through CONNECT ────────────────────────────────────

def _fake_proxy(reply: bytes):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    got = {}

    def _serve():
        conn, _ = srv.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(4096)
        got["head"] = data
        conn.sendall(reply)
        got["conn"] = conn

    threading.Thread(target=_serve, daemon=True).start()
    return srv, got


def test_connect_via_egress_proxy_sends_credentials_and_keeps_tunnel_bytes():
    from tools import cc_interactive_proxy as proxy
    srv, got = _fake_proxy(b"HTTP/1.1 200 Connection Established\r\n\r\nTLS")
    port = srv.getsockname()[1]
    sock = proxy._connect_via_egress_proxy(
        f"http://pawflow:v1.abc.def@127.0.0.1:{port}", "api.anthropic.com", 443)
    try:
        assert sock.recv(16) == b"TLS"
        head = got["head"].decode()
        assert head.startswith("CONNECT api.anthropic.com:443 HTTP/1.1\r\n")
        expected = base64.b64encode(b"pawflow:v1.abc.def").decode()
        assert f"Proxy-Authorization: Basic {expected}" in head
    finally:
        sock.close()
        srv.close()


def test_connect_via_egress_proxy_reports_refusal():
    from tools import cc_interactive_proxy as proxy
    body = b"PawFlow egress relay: relay 'R' is not connected"
    srv, _got = _fake_proxy(
        b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    try:
        with pytest.raises(ConnectionError, match="not connected"):
            proxy._connect_via_egress_proxy(
                f"http://pawflow:t@127.0.0.1:{srv.getsockname()[1]}",
                "api.anthropic.com", 443)
    finally:
        srv.close()


def test_connect_upstream_uses_egress_proxy_without_dns(monkeypatch):
    from tools import cc_interactive_proxy as proxy
    calls = []

    class Raw:
        def settimeout(self, value):
            pass

        def setsockopt(self, *args):
            pass
    raw = Raw()
    monkeypatch.setenv("PAWFLOW_EGRESS_PROXY", "http://pawflow:t@host.docker.internal:9090")
    monkeypatch.setenv("PAWFLOW_ANTHROPIC_UPSTREAM_IPS", "203.0.113.9")
    monkeypatch.setattr(proxy, "UPSTREAM_HOST", "api.anthropic.com")
    monkeypatch.setattr(proxy, "UPSTREAM_PORT", 443)
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy.socket, "getaddrinfo",
                        lambda *a, **k: pytest.fail("no local DNS with egress"))
    monkeypatch.setattr(proxy, "_connect_via_egress_proxy",
                        lambda url, host, port: calls.append((url, host, port)) or raw)
    assert proxy._connect_upstream() is raw
    assert calls == [("http://pawflow:t@host.docker.internal:9090",
                      "api.anthropic.com", 443)]
