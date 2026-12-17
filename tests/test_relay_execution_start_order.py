"""An unusable execution relay fails a start before any credential slot."""

import pytest

from core.cli_runtime import RelayRuntimeUnavailable


class Client:
    def __init__(self):
        self.touched = []

    def __getattr__(self, name):
        if name.startswith(("_get_session_workdir", "_codex_get_session_workdir")):
            return lambda *a, **k: "/tmp/wd"  # nosec B108 - never written.
        if name.startswith("_"):
            def _record(*a, **k):
                self.touched.append(name)
            return _record
        raise AttributeError(name)


@pytest.mark.parametrize("pool_path", [
    "core.claude_code_interactive_pool.InteractiveClaudeCodePool",
    "core.codex_interactive_pool.CodexInteractivePool",
])
def test_unavailable_relay_fails_first(monkeypatch, pool_path):
    module_name, class_name = pool_path.rsplit(".", 1)
    pool_cls = getattr(__import__(module_name, fromlist=[class_name]), class_name)
    pool = pool_cls.__new__(pool_cls)

    def _unavailable(*a, **k):
        raise RelayRuntimeUnavailable("execution relay 'vps1' is not connected")

    monkeypatch.setattr(pool_cls, "_relay_runtime", staticmethod(_unavailable))
    client = Client()
    with pytest.raises(RelayRuntimeUnavailable, match="not connected"):
        pool._start_new(client, "m", "u", "c", "a", ("u", "c", "a", "s"))
    assert not [n for n in client.touched if "credentials" in n]
