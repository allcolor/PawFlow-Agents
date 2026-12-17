"""LLM egress settings, proxy tokens and container proxy environment."""

import pytest

from core import llm_egress
from core.llm_egress import EgressSettings
from core.relay_proxy_url import CONV_RELAY_EXPR


def _getter(values):
    return lambda key, default=None: values.get(key, default)


def test_settings_off_without_relay():
    assert llm_egress.settings_from_config(_getter({})) is None
    assert llm_egress.settings_from_config(_getter({"egress_relay": "  "})) is None


def test_settings_defaults_host_and_stop():
    settings = llm_egress.settings_from_config(_getter({"egress_relay": "Laptop"}))
    assert settings == EgressSettings(relay_id="Laptop", via_host=True, fallback=False)


@pytest.mark.parametrize("local,fallback,expected", [
    (False, True, (False, True)),
    ("false", "true", (False, True)),
    ("0", "no", (False, False)),
    ("", "", (True, False)),
])
def test_settings_flags(local, fallback, expected):
    settings = llm_egress.settings_from_config(_getter({
        "egress_relay": "R", "egress_relay_local": local,
        "egress_fallback": fallback}))
    assert (settings.via_host, settings.fallback) == expected


def test_settings_expression_resolved(monkeypatch):
    import core.expression as expression
    monkeypatch.setattr(expression, "resolve_expression",
                        lambda raw, owner=None, conversation_id=None: "ConvRelay")
    settings = llm_egress.settings_from_config(
        _getter({"egress_relay": CONV_RELAY_EXPR}),
        user_id="u1", conversation_id="c1")
    assert settings.relay_id == "ConvRelay"


def test_settings_unresolved_expression_is_an_error(monkeypatch):
    import core.expression as expression
    monkeypatch.setattr(expression, "resolve_expression",
                        lambda raw, owner=None, conversation_id=None: "")
    with pytest.raises(ValueError):
        llm_egress.settings_from_config(_getter({"egress_relay": CONV_RELAY_EXPR}))


def test_settings_for_client_uses_cfg():
    class _Client:
        _user_id = "u"
        _conversation_id = "c"

        def _cfg(self, key, default=None):
            return {"egress_relay": "R", "egress_fallback": True}.get(key, default)
    assert llm_egress.settings_for_client(_Client()) == EgressSettings("R", True, True)
    assert llm_egress.settings_for_client(object()) is None


def test_token_round_trip():
    settings = EgressSettings(relay_id="Laptop", via_host=False, fallback=True)
    token = llm_egress.mint_token("user-1", "conv-1", settings)
    claims = llm_egress.verify_token(token)
    assert (claims.user_id, claims.conv_id, claims.relay_id,
            claims.via_host, claims.fallback) == ("user-1", "conv-1", "Laptop",
                                                  False, True)
    # URL-safe: it travels in the userinfo of HTTPS_PROXY.
    assert all(c.isalnum() or c in "-_." for c in token)


@pytest.mark.parametrize("mutate", [
    lambda t: t[:-2] + ("A" if t[-2] != "A" else "B") + t[-1],
    lambda t: "v2." + t.split(".", 1)[1],
    lambda t: t.split(".")[0] + "." + t.split(".")[1],
    lambda t: "",
    lambda t: "garbage",
])
def test_tampered_token_rejected(mutate):
    token = llm_egress.mint_token("u", "c", EgressSettings("R"))
    assert llm_egress.verify_token(mutate(token)) is None


def test_forged_claims_rejected():
    token = llm_egress.mint_token("u", "c", EgressSettings("R"))
    other = llm_egress.mint_token("attacker", "c", EgressSettings("R"))
    version, _body, sig = token.split(".")
    forged = ".".join([version, other.split(".")[1], sig])
    assert llm_egress.verify_token(forged) is None


def test_mint_requires_user_and_relay():
    with pytest.raises(ValueError):
        llm_egress.mint_token("", "c", EgressSettings("R"))
    with pytest.raises(ValueError):
        llm_egress.mint_token("u", "c", EgressSettings(""))


def test_container_proxy_env(monkeypatch):
    monkeypatch.setattr(llm_egress, "_listener_port", lambda: 9090)
    monkeypatch.setattr("core.docker_utils.get_host_ip", lambda: "host.docker.internal")
    env = llm_egress.container_proxy_env(
        "u", "c", EgressSettings("R"), extra_no_proxy=["api.anthropic.com", ""])
    assert env["HTTPS_PROXY"] == env["http_proxy"]
    assert env["HTTPS_PROXY"].startswith("http://pawflow:v1.")
    assert env["HTTPS_PROXY"].endswith("@host.docker.internal:9090")
    no_proxy = env["NO_PROXY"].split(",")
    assert no_proxy == ["localhost", "127.0.0.1", "::1", "host.docker.internal",
                        "api.anthropic.com"]
    token = env["HTTPS_PROXY"].split(":", 2)[2].split("@")[0]
    assert llm_egress.verify_token(token).relay_id == "R"


def test_container_proxy_env_off():
    assert llm_egress.container_proxy_env("u", "c", None) == {}


def test_server_proxy_url_uses_loopback(monkeypatch):
    monkeypatch.setattr(llm_egress, "_listener_port", lambda: 8443)
    url = llm_egress.proxy_url("u", "c", EgressSettings("R"), for_container=False)
    assert url.endswith("@127.0.0.1:8443")
