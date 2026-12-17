"""Container-name routing of Docker commands to relay execution hosts."""

import subprocess

import pytest

from core.cli_runtime import registry


@pytest.fixture(autouse=True)
def clean():
    registry._reset_for_tests()
    yield
    registry._reset_for_tests()


@pytest.mark.parametrize("args,name", [
    (["run", "-d", "--name", "pf-a", "img"], "pf-a"),
    (["run", "--name=pf-b", "img"], "pf-b"),
    (["exec", "--user", "1000:1000", "-e", "A=1", "pf-c", "tmux"], "pf-c"),
    (["exec", "-i", "pf-d", "tmux", "load-buffer", "-"], "pf-d"),
    (["cp", "/srv/a.py", "pf-e:/opt/a.py"], "pf-e"),
    (["cp", "C:\\stage\\a.py", "pf-f:/opt/a.py"], "pf-f"),
    (["inspect", "-f", "{{.State.Running}}", "pf-g"], "pf-g"),
    (["rm", "-f", "pf-h"], "pf-h"),
    (["ps", "-a"], ""),
    ([], ""),
])
def test_container_name_of(args, name):
    assert registry.container_name_of(args) == name


class Backend:
    relay_id = "vps1"

    def __init__(self):
        self.calls = []

    def run(self, args, **kw):
        self.calls.append((args, kw))
        return subprocess.CompletedProcess(args, 0, "remote", "")


def test_unbound_containers_run_locally_unchanged():
    seen = []

    def local(args, **kw):
        seen.append((args, kw))
        return subprocess.CompletedProcess(args, 0, "local", "")

    result = registry.docker_run(["rm", "-f", "pf-x"], local,
                                 capture_output=True, timeout=15)
    assert result.stdout == "local"
    assert seen == [(["rm", "-f", "pf-x"],
                     {"capture_output": True, "timeout": 15})]


def test_bound_containers_run_on_their_relay():
    backend = Backend()
    registry.bind("pf-x", backend)
    result = registry.docker_run(
        ["exec", "pf-x", "tmux", "ls"],
        lambda *a, **k: pytest.fail("must not run locally"),
        capture_output=True, text=True, timeout=10)
    assert result.stdout == "remote"
    assert backend.calls == [(["exec", "pf-x", "tmux", "ls"],
                              {"timeout": 10, "input": None, "env": None,
                               "text": True})]
    registry.unbind("pf-x")
    assert registry.backend_for("pf-x") is None


def test_only_named_variables_reach_the_relay():
    backend = Backend()
    registry.bind("pf-x", backend)
    registry.docker_run(
        ["exec", "-e", "PAWFLOW_MCP_API_KEY", "pf-x", "install"],
        lambda *a, **k: pytest.fail("must not run locally"),
        env={"PAWFLOW_MCP_API_KEY": "k", "AWS_SECRET": "leak", "PATH": "/bin"})
    assert backend.calls[0][1]["env"] == {"PAWFLOW_MCP_API_KEY": "k"}


def test_bind_requires_a_name():
    with pytest.raises(ValueError):
        registry.bind("", Backend())
