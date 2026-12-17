"""Egress relay for every CLI provider and server-side OAuth refresh.

See docs/LLM_EGRESS_RELAY.md. Claude Code interactive is covered by
tests/test_cci_egress.py.
"""

from types import SimpleNamespace

import pytest

from core import llm_egress

EGRESS = {"egress_relay": "Laptop"}


@pytest.fixture(autouse=True)
def _proxy_endpoint(monkeypatch):
    monkeypatch.setattr(llm_egress, "_listener_port", lambda: 9090)
    monkeypatch.setattr("core.docker_utils.get_host_ip",
                        lambda: "host.docker.internal")


def _claims(url):
    token = url.split(":", 2)[2].split("@")[0]
    return llm_egress.verify_token(token)


# ── helper ───────────────────────────────────────────────────────────

def test_client_proxy_env_off_container_and_host():
    off = SimpleNamespace(_cfg=lambda k, d=None: d)
    assert llm_egress.client_proxy_env(off, for_container=True) == {}
    on = SimpleNamespace(_cfg=lambda k, d=None: EGRESS.get(k, d),
                         _user_id="u", _conversation_id="c")
    container = llm_egress.client_proxy_env(on, for_container=True)
    assert container["HTTPS_PROXY"].endswith("@host.docker.internal:9090")
    assert "host.docker.internal" in container["NO_PROXY"]
    host = llm_egress.client_proxy_env(on, for_container=False)
    assert host["HTTPS_PROXY"].endswith("@127.0.0.1:9090")
    assert host["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert _claims(host["HTTPS_PROXY"]).relay_id == "Laptop"


def test_client_proxy_env_requires_user_when_on():
    on = SimpleNamespace(_cfg=lambda k, d=None: EGRESS.get(k, d))
    with pytest.raises(ValueError):
        llm_egress.client_proxy_env(on, for_container=True)


# ── batch CLI providers ──────────────────────────────────────────────

class _CapturePool:
    def __init__(self):
        self.extra_env = None

    def acquire(self, workspace_mount_args=None):
        return "container"

    def _exec(self, *args, extra_env=None, **kwargs):
        self.extra_env = extra_env
        return SimpleNamespace()  # a Popen-like process

    exec_claude = _exec
    exec_codex = _exec
    exec_gemini = _exec


def _no_mounts(monkeypatch):
    monkeypatch.setattr("core.cli_workspace_mounts.build_cli_workspace_mount_args",
                        lambda *a, **k: [])
    monkeypatch.setattr("core.cli_workspace_mounts.build_skill_mount_args",
                        lambda *a, **k: [])


@pytest.mark.parametrize("provider,pool_path,method,cmd", [
    ("claude-code", "core.claude_code_pool.ClaudeCodePool", "_pool_popen", ["claude"]),
    ("codex-app-server", "core.codex_pool.CodexPool", "_codex_pool_popen", ["app-server"]),
    ("gemini", "core.gemini_pool.GeminiPool", "_gemini_pool_popen", ["--acp"]),
])
def test_batch_cli_gets_proxy_env(monkeypatch, provider, pool_path, method, cmd):
    from core.llm_client import LLMClient
    pool = _CapturePool()
    monkeypatch.setattr(f"{pool_path}.instance", lambda: pool)
    _no_mounts(monkeypatch)
    client = LLMClient(provider=provider, config={"api_key": "k", **EGRESS})
    getattr(client, method)("/tmp/session", cmd, user_id="u", conversation_id="c")
    env = pool.extra_env
    assert env["HTTPS_PROXY"] == env["https_proxy"] == env["HTTP_PROXY"]
    claims = _claims(env["HTTPS_PROXY"])
    assert (claims.user_id, claims.conv_id, claims.relay_id) == ("u", "c", "Laptop")


def test_batch_cli_without_egress_has_no_proxy(monkeypatch):
    from core.llm_client import LLMClient
    pool = _CapturePool()
    monkeypatch.setattr("core.claude_code_pool.ClaudeCodePool.instance", lambda: pool)
    _no_mounts(monkeypatch)
    client = LLMClient(provider="claude-code", config={"api_key": "k"})
    client._pool_popen("/tmp/session", ["claude"], user_id="u", conversation_id="c")
    assert "HTTPS_PROXY" not in (pool.extra_env or {})


# ── ACP ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("provider,host", [
    ("acp", "127.0.0.1"), ("cursor-acp", "host.docker.internal"),
    ("antigravity-acp", "host.docker.internal"),
])
def test_acp_config_gets_proxy_env(provider, host):
    from core.llm_providers.acp import LLMAcpMixin
    client = SimpleNamespace(provider=provider,
                             _cfg=lambda k, d=None: EGRESS.get(k, d))
    config = {"env": {"KEEP": "1"}}
    out = LLMAcpMixin._acp_with_egress(client, config, "u", "c")
    assert out["env"]["KEEP"] == "1"
    assert out["env"]["HTTPS_PROXY"].endswith(f"@{host}:9090")
    assert config == {"env": {"KEEP": "1"}}  # not mutated


def test_acp_config_unchanged_without_egress():
    from core.llm_providers.acp import LLMAcpMixin
    client = SimpleNamespace(provider="acp", _cfg=lambda k, d=None: d)
    config = {"env": {}}
    assert LLMAcpMixin._acp_with_egress(client, config, "u", "c") is config


# ── OpenCode ─────────────────────────────────────────────────────────

def test_opencode_revision_and_env_follow_egress():
    from core.llm_providers.opencode import LLMOpenCodeMixin
    direct = SimpleNamespace(_cfg=lambda k, d=None: d)
    routed = SimpleNamespace(_cfg=lambda k, d=None: EGRESS.get(k, d),
                             _user_id="u", _conversation_id="c")
    config = {"env": {}, "mcp_mode": "none"}
    assert (LLMOpenCodeMixin._opencode_revision(direct, config, "m")
            != LLMOpenCodeMixin._opencode_revision(routed, config, "m"))
    live = SimpleNamespace(internal_token="")
    env = LLMOpenCodeMixin._opencode_environment(
        routed, live, ("u", "c", "a", "svc"), config)
    assert env["HTTPS_PROXY"].endswith("@host.docker.internal:9090")


# ── Antigravity observer and Codex interactive ───────────────────────

def test_antigravity_session_recreated_when_egress_changes():
    from core._antigravity_base import AntigravityObserverSession
    from core.antigravity_observer_pool import AntigravityObserverPool
    state = AntigravityObserverSession(
        key=("u", "c", "a", "svc"), name="ctr", workdir="/w",
        container_workdir="/cc_sessions/c/a", log_path="/l")
    routed = SimpleNamespace(provider="antigravity-interactive",
                             _cfg=lambda k, d=None: EGRESS.get(k, d))
    assert not AntigravityObserverPool._session_compatible(state, routed)
    state.egress = "Laptop|host=1|fallback=0"
    assert AntigravityObserverPool._session_compatible(state, routed)


def test_antigravity_proxy_start_with_egress_skips_dns(monkeypatch, tmp_path):
    from core.antigravity_observer_pool import AntigravityObserverPool
    calls = []

    class _Run:
        returncode = 0
        stdout = ""
        stderr = ""
    pool = AntigravityObserverPool()
    monkeypatch.setattr(pool, "_resolve_upstream_ips",
                        lambda: pytest.fail("no DNS on the server with egress"))
    monkeypatch.setattr(pool, "_container_session_path", lambda p: "/cc_sessions/x")
    monkeypatch.setattr(pool, "_wait_for_proxy_start", lambda *a, **k: None)
    monkeypatch.setattr("core.antigravity_observer_pool.docker_cmd", lambda: ["docker"])
    monkeypatch.setattr("core.antigravity_observer_pool.subprocess.run",
                        lambda cmd, **k: calls.append(cmd) or _Run())
    certs = SimpleNamespace(cert_path="/c/leaf.crt", key_path="/c/leaf.key")
    pool._start_proxy(name="ctr", container_workdir="/cc_sessions_host/u/c/a",
                      log_path=str(tmp_path / "l.jsonl"), certs=certs,
                      egress_proxy="http://pawflow:t@host.docker.internal:9090")
    assert "PAWFLOW_EGRESS_PROXY=http://pawflow:t@host.docker.internal:9090" in calls[0]
    assert "PAWFLOW_AG_UPSTREAM_IPS=" in calls[0]


def test_ag_observer_upstream_uses_egress_proxy(monkeypatch):
    from tools import ag_observer_proxy as proxy
    seen = []

    class _Ctx:
        def set_alpn_protocols(self, protocols):
            pass

        def wrap_socket(self, raw, server_hostname=""):
            seen.append(("wrap", server_hostname))
            return SimpleNamespace(settimeout=lambda v: None)
    monkeypatch.setenv("PAWFLOW_EGRESS_PROXY", "http://pawflow:t@host.docker.internal:9090")
    monkeypatch.setattr(proxy.ssl, "create_default_context", lambda: _Ctx())
    monkeypatch.setattr(proxy, "_resolve_upstream_ips",
                        lambda: pytest.fail("no local DNS with egress"))
    monkeypatch.setattr(proxy, "_connect_via_egress_proxy",
                        lambda url, host, port: seen.append((url, host, port)) or object())
    proxy._connect_upstream("h2")
    assert seen[0] == ("http://pawflow:t@host.docker.internal:9090",
                       proxy.UPSTREAM_HOST, proxy.UPSTREAM_PORT)
    assert seen[1] == ("wrap", proxy.UPSTREAM_HOST)


def test_codex_interactive_launch_routes_mitm_upstream(monkeypatch, tmp_path):
    from core.codex_interactive_pool import CodexInteractivePool
    pool = CodexInteractivePool  # static method: no pool instance
    sig, env, upstream = pool._egress_launch(
        SimpleNamespace(_cfg=lambda k, d=None: EGRESS.get(k, d)), "u", "c",
        mitm_hosts=("chatgpt.com",))
    assert sig == "Laptop|host=1|fallback=0"
    assert "chatgpt.com" in env["NO_PROXY"].split(",")
    assert _claims(upstream).relay_id == "Laptop"
    sig, env, upstream = pool._egress_launch(
        SimpleNamespace(_cfg=lambda k, d=None: EGRESS.get(k, d)), "u", "c")
    assert upstream == ""  # managed mode: no MITM upstream
    assert env["HTTPS_PROXY"]


# ── API providers ────────────────────────────────────────────────────

@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "10.0.0.5",
                                  "host.docker.internal", "192.168.1.20"])
def test_api_connection_keeps_local_targets_direct(host):
    routed = SimpleNamespace(_cfg=lambda k, d=None: EGRESS.get(k, d),
                             _user_id="u", _conversation_id="c")
    conn = llm_egress.api_connection(routed, "https", host, 8443, timeout=5)
    assert (conn.host, conn._tunnel_host) == (host, None)


def test_api_connection_tunnels_public_targets():
    routed = SimpleNamespace(_cfg=lambda k, d=None: EGRESS.get(k, d))
    conn = llm_egress.api_connection(
        routed, "https", "api.openai.com", None, timeout=5,
        user_id="u", conversation_id="c")
    assert (conn.host, conn.port) == ("127.0.0.1", 9090)
    assert (conn._tunnel_host, conn._tunnel_port) == ("api.openai.com", 443)
    plain = llm_egress.api_connection(
        routed, "http", "example.com", None, timeout=5,
        user_id="u", conversation_id="c")
    assert (plain._tunnel_host, plain._tunnel_port) == ("example.com", 80)


def test_api_connection_direct_without_egress():
    direct = SimpleNamespace(_cfg=lambda k, d=None: d)
    conn = llm_egress.api_connection(direct, "https", "api.openai.com", None)
    assert (conn.host, conn._tunnel_host) == ("api.openai.com", None)


def test_refresh_egress_kwargs(monkeypatch):
    monkeypatch.setattr(llm_egress, "server_proxy_url_for_service",
                        lambda sid, **k: "http://p" if sid == "svc" else "")
    assert llm_egress.refresh_egress_kwargs("svc") == {"egress_proxy": "http://p"}
    assert llm_egress.refresh_egress_kwargs("other") == {}


# ── server-side OAuth refresh ────────────────────────────────────────

def test_https_connection_direct_and_tunnelled():
    direct = llm_egress.https_connection("platform.claude.com")
    assert (direct.host, direct.port) == ("platform.claude.com", 443)
    tunnelled = llm_egress.https_connection(
        "platform.claude.com", egress_proxy="http://pawflow:tok@127.0.0.1:9090")
    assert (tunnelled.host, tunnelled.port) == ("127.0.0.1", 9090)
    assert (tunnelled._tunnel_host, tunnelled._tunnel_port) == ("platform.claude.com", 443)
    import base64
    expected = base64.b64encode(b"pawflow:tok").decode()
    assert tunnelled._tunnel_headers["Proxy-Authorization"] == f"Basic {expected}"


def test_server_proxy_url_for_service(monkeypatch):
    sdef = SimpleNamespace(config={"egress_relay": "Laptop", "egress_fallback": True})
    monkeypatch.setattr("services.llm_credential_oauth.get_service_def",
                        lambda sid, user_id="", conv_id="": sdef if sid == "svc" else None)
    url = llm_egress.server_proxy_url_for_service(
        "svc", user_id="u", conversation_id="c")
    assert url.endswith("@127.0.0.1:9090")
    assert _claims(url).fallback is True
    assert llm_egress.server_proxy_url_for_service("other", user_id="u") == ""
    assert llm_egress.server_proxy_url_for_service("", user_id="u") == ""


@pytest.mark.parametrize("module,func", [
    ("core.llm_providers._codex_credentials", "refresh_oauth_token"),
    ("core.llm_providers.gemini_session", "refresh_oauth_token"),
    ("core.llm_providers.claude_code_session", "ClaudeCodeSessionMixin._refresh_oauth_token"),
])
def test_refresh_functions_pass_egress_proxy(monkeypatch, module, func):
    import importlib
    import json
    seen = []

    class _Resp:
        status = 200

        def read(self):
            return json.dumps({"access_token": "a", "refresh_token": "r",
                               "expires_in": 60, "id_token": ""}).encode()

    class _Conn:
        def request(self, *a, **k):
            pass

        def getresponse(self):
            return _Resp()

        def close(self):
            pass

    def _fake(host, port=443, *, egress_proxy="", timeout=15):
        seen.append((host, egress_proxy))
        return _Conn()
    monkeypatch.setattr(llm_egress, "https_connection", _fake)
    target = importlib.import_module(module)
    for part in func.split("."):
        target = getattr(target, part)
    try:
        target("refresh", egress_proxy="http://pawflow:t@127.0.0.1:9090")
    except Exception:
        pass  # provider-specific parsing is not under test here
    assert seen and seen[0][1] == "http://pawflow:t@127.0.0.1:9090"
