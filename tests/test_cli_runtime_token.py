"""Runtime capability tokens of CLI containers on relay hosts."""

import pytest

import core.cli_runtime.runtime_token as rt


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setattr(rt, "_signing_key", lambda: b"k" * 32)
    monkeypatch.setattr(rt, "_revoked", set())


def _mint(**kw):
    args = dict(runtime_id="rt-1", user_id="alice", conv_id="c1",
                agent_name="worker", relay_id="vps1", now=1000.0,
                ttl_seconds=60)
    args.update(kw)
    return rt.mint_runtime_token(**args)


def test_roundtrip_and_runtime_binding():
    token = _mint()
    claims = rt.verify_runtime_token(token, runtime_id="rt-1", now=1010.0)
    assert claims and claims.user_id == "alice" and claims.relay_id == "vps1"
    assert claims.agent_name == "worker" and claims.conv_id == "c1"
    assert rt.verify_runtime_token(token, runtime_id="rt-2", now=1010.0) is None


def test_expired_tampered_and_revoked_tokens_fail():
    token = _mint()
    assert rt.verify_runtime_token(token, now=1061.0) is None
    version, body, sig = token.split(".")
    assert rt.verify_runtime_token(f"{version}.{body}x.{sig}", now=1010.0) is None
    assert rt.verify_runtime_token("garbage", now=1010.0) is None
    rt.revoke_runtime("rt-1")
    assert rt.verify_runtime_token(token, now=1010.0) is None


@pytest.mark.parametrize("field", ["runtime_id", "user_id", "relay_id"])
def test_required_fields(field):
    with pytest.raises(ValueError):
        _mint(**{field: ""})
